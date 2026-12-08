"""
작업 관리자 클론 (Windows) - 최적화 + 효율성 모드 버전
 - 데이터 수집은 백그라운드 스레드, UI는 바뀐 부분만 갱신 (렉 최소화)
 - 최소화/다른 탭일 때는 수집·그리기 자동 절약
 - 효율성 모드(앱 절전): 우선순위 낮춤 + EcoQoS 전원 제한
 - 프로세스 종료 / 트리 종료 / 일시 중단 / 우선순위 / 파일 위치

필요: pip install psutil
exe:  pip install pyinstaller
      pyinstaller --onefile --noconsole taskmgr.py
"""
import ctypes
import os
import platform
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import messagebox, ttk

import psutil

HIST = 60
CPU_COUNT = psutil.cpu_count(logical=True) or 1
IS_WIN = sys.platform == "win32"
SPEEDS = {"빠르게 (1초)": 1.0, "보통 (2초)": 2.0, "느리게 (4초)": 4.0}

# ───────────────────── Win32: 효율성 모드(EcoQoS) ─────────────────────
class PTS(ctypes.Structure):  # PROCESS_POWER_THROTTLING_STATE
    _fields_ = [("Version", ctypes.c_ulong),
                ("ControlMask", ctypes.c_ulong),
                ("StateMask", ctypes.c_ulong)]


k32 = None
if IS_WIN:
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p, ctypes.c_ulong]
        k32.GetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_void_p, ctypes.c_ulong]
    except Exception:
        k32 = None

PROC_POWER_THROTTLING = 4
QUERY_LIMITED = 0x1000
SET_INFO = 0x0200


def eco_get(pid):
    """효율성 모드 켜져 있으면 True, 꺼져 있으면 False, 모르면 None"""
    if not k32:
        return None
    try:
        h = k32.OpenProcess(QUERY_LIMITED, False, pid)
        if not h:
            return None
        try:
            s = PTS()
            if k32.GetProcessInformation(h, PROC_POWER_THROTTLING,
                                         ctypes.byref(s), ctypes.sizeof(s)):
                return bool(s.ControlMask & 1 and s.StateMask & 1)
            return None
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def eco_set(pid, on):
    """효율성 모드 켜기/끄기 (실패 시 예외)"""
    if not k32:
        raise OSError("이 윈도우 버전에서는 효율성 모드를 지원하지 않습니다.")
    h = k32.OpenProcess(SET_INFO | QUERY_LIMITED, False, pid)
    if not h:
        raise PermissionError("액세스 거부")
    try:
        def call(ctl, st):
            s = PTS(1, ctl, st)
            return bool(k32.SetProcessInformation(
                h, PROC_POWER_THROTTLING, ctypes.byref(s), ctypes.sizeof(s)))
        if on:
            ok = call(1, 1)
        else:
            ok = call(0, 0) or call(1, 0)
        if not ok:
            raise OSError(f"SetProcessInformation 실패 ({ctypes.get_last_error()})")
    finally:
        k32.CloseHandle(h)
    p = psutil.Process(pid)
    try:
        p.nice(psutil.IDLE_PRIORITY_CLASS if on else psutil.NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


# ───────────────────────── 유틸 ─────────────────────────
def fmt_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_rate(n):
    return fmt_bytes(n) + "/s"


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    try:
        if getattr(sys, "frozen", False):
            exe, params = sys.executable, ""
        else:
            exe = sys.executable
            params = " ".join(f'"{a}"' for a in sys.argv)
        ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return True
    except Exception:
        return False


def get_cpu_name():
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                           r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    except Exception:
        return platform.processor() or "CPU"


def get_gpu_names():
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_VideoController).Name"],
            creationflags=0x08000000, timeout=10, text=True, errors="ignore")
        names = [l.strip() for l in out.splitlines() if l.strip()]
        return ", ".join(names) if names else "GPU"
    except Exception:
        return "GPU"


# ───────────────────── GPU 모니터 (PDH 카운터) ─────────────────────
class GpuMonitor(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.total = None
        self.per_pid = {}
        self.name = "GPU"
        self.interval = 2.0
        self.active = True

    def run(self):
        threading.Thread(target=lambda: setattr(self, "name", get_gpu_names()),
                         daemon=True).start()
        try:
            pdh = ctypes.windll.pdh
        except Exception:
            return

        class Val(ctypes.Structure):
            _fields_ = [("CStatus", ctypes.c_ulong), ("dbl", ctypes.c_double)]

        class Item(ctypes.Structure):
            _fields_ = [("name", ctypes.c_wchar_p), ("val", Val)]

        q = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)):
            return
        c = ctypes.c_void_p()
        if pdh.PdhAddEnglishCounterW(
                q, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(c)):
            return
        pdh.PdhCollectQueryData(q)

        while True:
            time.sleep(self.interval)
            if not self.active:
                continue
            try:
                if pdh.PdhCollectQueryData(q):
                    continue
                size = ctypes.c_ulong(0)
                count = ctypes.c_ulong(0)
                pdh.PdhGetFormattedCounterArrayW(
                    c, 0x200, ctypes.byref(size), ctypes.byref(count), None)
                if size.value == 0:
                    continue
                buf = ctypes.create_string_buffer(size.value)
                if pdh.PdhGetFormattedCounterArrayW(
                        c, 0x200, ctypes.byref(size), ctypes.byref(count), buf):
                    continue
                items = ctypes.cast(buf, ctypes.POINTER(Item))
                per_pid, groups, pe = {}, {}, {}
                for i in range(count.value):
                    name, v = items[i].name, items[i].val.dbl
                    if not name or not name.startswith("pid_"):
                        continue
                    pid = int(name.split("_")[1])
                    luid = name.split("_phys")[0].split("luid_")[-1]
                    eng = name.split("engtype_")[-1]
                    pe[(pid, eng)] = pe.get((pid, eng), 0.0) + v
                    groups[(luid, eng)] = groups.get((luid, eng), 0.0) + v
                for (pid, _e), v in pe.items():
                    per_pid[pid] = min(100.0, max(per_pid.get(pid, 0.0), v))
                self.per_pid = per_pid
                self.total = min(100.0, max(groups.values())) if groups else 0.0
            except Exception:
                continue


# ───────────────────────── 그래프 위젯 ─────────────────────────
class Graph(tk.Canvas):
    def __init__(self, master, color, **kw):
        super().__init__(master, height=90, bg="white", highlightthickness=1,
                         highlightbackground=color, **kw)
        self.color = color

    def draw(self, values, maxv=100.0):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 10 or h < 10:
            return
        for i in range(1, 4):
            y = h * i / 4
            self.create_line(0, y, w, y, fill="#e6eef5")
        if not values:
            return
        maxv = max(maxv, 1e-9)
        step = w / (HIST - 1)
        off = HIST - len(values)
        pts = []
        for i, v in enumerate(values):
            pts += [(off + i) * step, h - 1 - min(v / maxv, 1.0) * (h - 2)]
        if len(pts) >= 4:
            self.create_polygon([pts[0], h] + pts + [pts[-2], h],
                                fill=self.color, stipple="gray25", outline="")
            self.create_line(pts, fill=self.color, width=2)


# ───────────────────────── 메인 앱 ─────────────────────────
class TaskManager(tk.Tk):
    COLS = [
        ("name", "이름", 230, "w"),
        ("pid", "PID", 70, "e"),
        ("status", "상태", 100, "w"),
        ("cpu", "CPU", 80, "e"),
        ("mem", "메모리", 100, "e"),
        ("disk", "디스크", 100, "e"),
        ("gpu", "GPU", 70, "e"),
        ("user", "사용자", 140, "w"),
    ]

    def __init__(self):
        super().__init__()
        self.title("작업 관리자" + (" (관리자)" if is_admin() else ""))
        self.geometry("1000x680")
        self.minsize(820, 520)
        try:
            self.option_add("*Font", ("맑은 고딕", 9))
            ttk.Style().configure("Treeview", rowheight=22)
        except Exception:
            pass

        # 백그라운드 수집 스레드와 공유
        self.interval = 2.0
        self.active = True
        self.snap = None
        self.snap_ver = 0
        self.seen_ver = -1
        self.info = {}      # pid -> (create_time, user, exe, eco)
        self.prev_io = {}
        self.last_t = time.time()

        self.rows = {}
        self.sys = {}
        self.shown = {}     # iid -> (vals, tags) 마지막으로 그린 값
        self.heads = {}
        self.sort_col, self.sort_rev = "cpu", True
        self.paused = False

        self.gpu = GpuMonitor()
        self.gpu.start()

        self.h = {k: deque(maxlen=HIST) for k in ("cpu", "mem", "disk", "net", "gpu")}
        self.prev_disk = psutil.disk_io_counters()
        self.prev_net = psutil.net_io_counters()
        self.cpu_name = get_cpu_name()
        self.boot = psutil.boot_time()

        self._build_ui()
        psutil.cpu_percent(None)
        threading.Thread(target=self.collect_loop, daemon=True).start()
        self.after(500, self.poll)

    # ── UI 구성 ──
    def _build_ui(self):
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True)
        self.tab_proc = ttk.Frame(self.nb)
        self.tab_perf = ttk.Frame(self.nb)
        self.nb.add(self.tab_proc, text=" 프로세스 ")
        self.nb.add(self.tab_perf, text=" 성능 ")
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self.render(force=True))
        self._build_proc_tab()
        self._build_perf_tab()

    def _build_proc_tab(self):
        top = ttk.Frame(self.tab_proc)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Label(top, text="검색:").pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *a: self.apply_rows())
        ttk.Entry(top, textvariable=self.search, width=24).pack(side="left", padx=6)
        self.pause_btn = ttk.Button(top, text="일시 정지", command=self.toggle_pause)
        self.pause_btn.pack(side="left", padx=2)
        ttk.Label(top, text="  업데이트:").pack(side="left")
        self.speed = ttk.Combobox(top, values=list(SPEEDS), width=11, state="readonly")
        self.speed.set("보통 (2초)")
        self.speed.pack(side="left", padx=4)
        self.speed.bind("<<ComboboxSelected>>", self.on_speed)

        if not is_admin():
            ttk.Button(top, text="관리자 권한으로 다시 실행",
                       command=self.do_admin).pack(side="right")
        ttk.Button(top, text="작업 끝내기", command=self.kill_selected).pack(side="right", padx=4)
        ttk.Button(top, text="효율성 모드", command=self.toggle_eco).pack(side="right", padx=4)

        frame = ttk.Frame(self.tab_proc)
        frame.pack(fill="both", expand=True, padx=8)
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in self.COLS],
                                 show="headings", selectmode="browse")
        for key, text, width, anchor in self.COLS:
            self.tree.heading(key, text=text, command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "name"))
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("hot", background="#fff4ce")
        self.tree.tag_configure("hotter", background="#ffd9b3")
        self.tree.tag_configure("eco", foreground="#0a7d33")

        self.status = ttk.Label(self.tab_proc, anchor="w")
        self.status.pack(fill="x", padx=8, pady=4)

        self.menu = tk.Menu(self, tearoff=0)
        self.menu.add_command(label="작업 끝내기", command=self.kill_selected)
        self.menu.add_command(label="프로세스 트리 끝내기",
                              command=lambda: self.kill_selected(tree=True))
        self.menu.add_separator()
        self.menu.add_command(label="효율성 모드", command=self.toggle_eco)  # index 3
        self.menu.add_command(label="일시 중단", command=lambda: self.suspend(True))
        self.menu.add_command(label="계속", command=lambda: self.suspend(False))
        pri = tk.Menu(self.menu, tearoff=0)
        for label, val in (("높음", psutil.HIGH_PRIORITY_CLASS),
                           ("보통 이상", psutil.ABOVE_NORMAL_PRIORITY_CLASS),
                           ("보통", psutil.NORMAL_PRIORITY_CLASS),
                           ("보통 이하", psutil.BELOW_NORMAL_PRIORITY_CLASS),
                           ("낮음", psutil.IDLE_PRIORITY_CLASS)):
            pri.add_command(label=label, command=lambda v=val: self.set_priority(v))
        self.menu.add_cascade(label="우선 순위 설정", menu=pri)
        self.menu.add_separator()
        self.menu.add_command(label="파일 위치 열기", command=self.open_location)
        self.tree.bind("<Button-3>", self.popup)
        self.tree.bind("<Delete>", lambda e: self.kill_selected())

    def _build_perf_tab(self):
        grid = ttk.Frame(self.tab_perf)
        grid.pack(fill="both", expand=True, padx=10, pady=10)
        for i in range(2):
            grid.columnconfigure(i, weight=1, uniform="c")
        specs = [("cpu", "CPU", "#1b7fbf"), ("mem", "메모리", "#8212af"),
                 ("disk", "디스크", "#4a9a2a"), ("net", "네트워크", "#a74f01"),
                 ("gpu", "GPU", "#1b7fbf")]
        self.cards = {}
        for idx, (key, title, color) in enumerate(specs):
            f = ttk.LabelFrame(grid, text=f" {title} ")
            f.grid(row=idx // 2, column=idx % 2, sticky="nsew", padx=6, pady=6)
            grid.rowconfigure(idx // 2, weight=1)
            val = ttk.Label(f, text="-", font=("맑은 고딕", 14, "bold"))
            val.pack(anchor="w", padx=8, pady=(6, 0))
            sub = ttk.Label(f, text="", foreground="#555")
            sub.pack(anchor="w", padx=8)
            g = Graph(f, color)
            g.pack(fill="both", expand=True, padx=8, pady=8)
            self.cards[key] = (val, sub, g)
        info = ttk.LabelFrame(grid, text=" 시스템 정보 ")
        info.grid(row=2, column=1, sticky="nsew", padx=6, pady=6)
        grid.rowconfigure(2, weight=1)
        self.info_lbl = ttk.Label(info, justify="left", anchor="nw")
        self.info_lbl.pack(fill="both", expand=True, padx=8, pady=8)

    # ── 설정/동작 ──
    def on_speed(self, _=None):
        self.interval = SPEEDS[self.speed.get()]
        self.gpu.interval = self.interval

    def toggle_pause(self):
        self.paused = not self.paused
        self.pause_btn.config(text="계속" if self.paused else "일시 정지")

    def do_admin(self):
        if messagebox.askyesno("관리자 권한", "관리자 권한으로 다시 실행할까요?"):
            if relaunch_as_admin():
                self.destroy()
                sys.exit(0)

    def sort_by(self, col):
        if self.sort_col == col:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_col = col
            self.sort_rev = col in ("cpu", "mem", "disk", "gpu")
        self.apply_rows()

    def popup(self, e):
        iid = self.tree.identify_row(e.y)
        if iid:
            self.tree.selection_set(iid)
            on = self.info.get(int(iid), (0, 0, 0, None))[3]
            self.menu.entryconfig(3, label="효율성 모드 끄기" if on else "효율성 모드 켜기")
            self.menu.tk_popup(e.x_root, e.y_root)

    def selected_pid(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def toggle_eco(self):
        pid = self.selected_pid()
        if pid is None:
            messagebox.showinfo("효율성 모드", "프로세스를 먼저 선택하세요.")
            return
        if pid in (0, 4):
            messagebox.showwarning("효율성 모드", "시스템 프로세스에는 사용할 수 없습니다.")
            return
        cur = self.info.get(pid, (0, "-", None, None))
        on = not bool(cur[3])
        name = self.rows.get(pid, {}).get("name", str(pid))
        if on and not messagebox.askyesno(
                "효율성 모드 켜기",
                f"'{name}' 에 효율성 모드를 켤까요?\n"
                "우선순위가 낮아지고 전력 사용이 제한되어 느려질 수 있습니다."):
            return
        try:
            eco_set(pid, on)
            self.info[pid] = (cur[0], cur[1], cur[2], on)
            if pid in self.rows:
                self.rows[pid]["eco"] = on
                self.rows[pid]["status"] = "효율성 모드" if on else "실행 중"
            self.apply_rows()
        except psutil.NoSuchProcess:
            pass
        except PermissionError:
            messagebox.showerror("액세스 거부",
                                 "권한이 없습니다. '관리자 권한으로 다시 실행'을 눌러보세요.")
        except Exception as ex:
            messagebox.showerror("오류", str(ex))

    def kill_selected(self, tree=False):
        pid = self.selected_pid()
        if pid is None:
            return
        name = self.rows.get(pid, {}).get("name", "?")
        if pid in (0, 4, os.getpid()):
            messagebox.showwarning("종료 불가", "이 프로세스는 종료할 수 없습니다.")
            return
        msg = (f"'{name}' (PID {pid}) 프로세스{' 트리' if tree else ''}를 종료할까요?\n"
               "저장하지 않은 데이터는 사라집니다.")
        if not messagebox.askyesno("작업 끝내기", msg):
            return
        try:
            p = psutil.Process(pid)
            targets = (p.children(recursive=True)[::-1] + [p]) if tree else [p]
            for t in targets:
                try:
                    t.kill()
                except psutil.NoSuchProcess:
                    pass
            for t in targets:
                self.rows.pop(t.pid, None)
            self.apply_rows()
        except psutil.AccessDenied:
            messagebox.showerror("액세스 거부",
                                 "권한이 없습니다. '관리자 권한으로 다시 실행'을 눌러보세요.")
        except psutil.NoSuchProcess:
            pass
        except Exception as ex:
            messagebox.showerror("오류", str(ex))

    def suspend(self, stop):
        pid = self.selected_pid()
        if pid is None:
            return
        try:
            p = psutil.Process(pid)
            p.suspend() if stop else p.resume()
        except psutil.AccessDenied:
            messagebox.showerror("액세스 거부", "권한이 없습니다.")
        except Exception as ex:
            messagebox.showerror("오류", str(ex))

    def set_priority(self, val):
        pid = self.selected_pid()
        if pid is None:
            return
        try:
            psutil.Process(pid).nice(val)
        except psutil.AccessDenied:
            messagebox.showerror("액세스 거부", "권한이 없습니다.")
        except Exception as ex:
            messagebox.showerror("오류", str(ex))

    def open_location(self):
        pid = self.selected_pid()
        exe = self.info.get(pid, (0, 0, None, None))[2] if pid is not None else None
        if exe and os.path.exists(exe):
            subprocess.Popen(["explorer", "/select,", exe])
        else:
            messagebox.showinfo("파일 위치", "실행 파일 경로를 알 수 없습니다.")

    # ───────── 백그라운드 수집 ─────────
    def collect_loop(self):
        while True:
            if not self.active or self.paused:
                self.last_t = time.time()
                time.sleep(0.4)
                continue
            t0 = time.time()
            try:
                self.snap = self.collect()
                self.snap_ver += 1
            except Exception:
                pass
            time.sleep(max(0.2, self.interval - (time.time() - t0)))

    def collect(self):
        now = time.time()
        dt = max(now - self.last_t, 0.001)
        self.last_t = now
        gpu_map = self.gpu.per_pid
        alive, rows = set(), {}
        budget = 40  # 사용자/경로/효율성 조회는 한 번에 조금씩
        attrs = ["pid", "name", "status", "cpu_percent", "memory_info",
                 "io_counters", "create_time"]
        for p in psutil.process_iter(attrs, ad_value=None):
            i = p.info
            pid = i["pid"]
            if pid == 0:
                continue
            alive.add(pid)
            ct = i["create_time"]
            inf = self.info.get(pid)
            if inf is None or inf[0] != ct:
                if budget > 0:
                    budget -= 1
                    try:
                        user = p.username().split("\\")[-1]
                    except Exception:
                        user = "-"
                    try:
                        exe = p.exe()
                    except Exception:
                        exe = None
                    inf = (ct, user, exe, eco_get(pid))
                    self.info[pid] = inf
                else:
                    inf = (ct, "...", None, None)
            mi = i["memory_info"]
            io = i["io_counters"]
            disk = 0.0
            if io:
                tot = io.read_bytes + io.write_bytes
                prev = self.prev_io.get(pid)
                if prev is not None:
                    disk = max(0, tot - prev) / dt
                self.prev_io[pid] = tot
            eco = bool(inf[3])
            if i["name"] is None:      # 접근 불가한 보호된 시스템 프로세스
                st = "-"
            elif i["status"] == psutil.STATUS_STOPPED:
                st = "일시 중단됨"
            elif eco:
                st = "효율성 모드"
            else:
                st = "실행 중"
            rows[pid] = dict(name=i["name"] or "(보호된 프로세스)", pid=pid, status=st,
                             cpu=(i["cpu_percent"] or 0.0) / CPU_COUNT,
                             mem=mi.rss if mi else 0, disk=disk,
                             gpu=gpu_map.get(pid, 0.0), user=inf[1], eco=eco)
        for d in (self.info, self.prev_io):
            for pid in list(d):
                if pid not in alive:
                    del d[pid]

        # 시스템 전체 수치
        cpu = psutil.cpu_percent(None)
        vm = psutil.virtual_memory()
        d = psutil.disk_io_counters()
        n = psutil.net_io_counters()
        if d and self.prev_disk:
            rd = (d.read_bytes - self.prev_disk.read_bytes) / dt
            wr = (d.write_bytes - self.prev_disk.write_bytes) / dt
            busy = ((d.read_time + d.write_time) -
                    (self.prev_disk.read_time + self.prev_disk.write_time)) / (dt * 10)
        else:
            rd = wr = busy = 0
        self.prev_disk = d
        up = (n.bytes_sent - self.prev_net.bytes_sent) / dt
        down = (n.bytes_recv - self.prev_net.bytes_recv) / dt
        self.prev_net = n
        busy = min(100.0, max(0.0, busy))
        gt = self.gpu.total
        h = self.h
        h["cpu"].append(cpu)
        h["mem"].append(vm.percent)
        h["disk"].append(busy)
        h["net"].append(up + down)
        h["gpu"].append(gt if gt is not None else 0)
        try:
            freq = psutil.cpu_freq()
            ghz = freq.current / 1000 if freq else None
        except Exception:
            ghz = None
        sysinfo = dict(cpu=cpu, mem_pct=vm.percent, mem_used=vm.used, mem_total=vm.total,
                       disk=busy, rd=rd, wr=wr, up=up, down=down, gpu=gt, ghz=ghz,
                       hist={k: list(v) for k, v in h.items()}, nproc=len(rows))
        return rows, sysinfo

    # ───────── UI 갱신 (바뀐 부분만) ─────────
    def poll(self):
        self.active = self.state() != "iconic"
        if self.snap_ver != self.seen_ver and self.snap:
            self.seen_ver = self.snap_ver
            self.rows, self.sys = self.snap
            self.render()
        self.gpu.active = self.active
        self.after(400, self.poll)

    def render(self, force=False):
        if not self.active and not force:
            return
        try:
            tab = self.nb.index("current")
        except Exception:
            tab = 0
        if tab == 0:
            self.apply_rows()
        else:
            self.update_perf()

    def _heading(self, col, text):
        if self.heads.get(col) != text:
            self.heads[col] = text
            self.tree.heading(col, text=text)

    def apply_rows(self):
        if not self.rows:
            return
        q = self.search.get().strip().lower()
        data = [r for r in self.rows.values()
                if not q or q in r["name"].lower() or q == str(r["pid"])]
        key = self.sort_col
        data.sort(key=lambda r: (r[key].lower() if isinstance(r[key], str) else r[key]),
                  reverse=self.sort_rev)
        gpu_ok = self.gpu.total is not None
        order, wanted = [], set()
        for r in data:
            iid = str(r["pid"])
            order.append(iid)
            wanted.add(iid)
            vals = (r["name"], r["pid"], r["status"], f'{r["cpu"]:.1f}%',
                    fmt_bytes(r["mem"]), f'{r["disk"] / 1048576:.1f} MB/s',
                    f'{r["gpu"]:.1f}%' if gpu_ok else "-", r["user"])
            tags = []
            if r["cpu"] > 30:
                tags.append("hotter")
            elif r["cpu"] > 10:
                tags.append("hot")
            if r["eco"]:
                tags.append("eco")
            tags = tuple(tags)
            old = self.shown.get(iid)
            if old is None:
                self.tree.insert("", "end", iid=iid, values=vals, tags=tags)
                self.shown[iid] = (vals, tags)
            elif old != (vals, tags):
                self.tree.item(iid, values=vals, tags=tags)
                self.shown[iid] = (vals, tags)
        for iid in [i for i in self.shown if i not in wanted]:
            if self.tree.exists(iid):
                self.tree.delete(iid)
            del self.shown[iid]
        if list(self.tree.get_children()) != order:   # 순서가 바뀔 때만 한 번에 재배치
            self.tree.set_children("", *order)

        s = self.sys
        if s:
            self._heading("cpu", f"CPU {s['cpu']:.0f}%")
            self._heading("mem", f"메모리 {s['mem_pct']:.0f}%")
            self._heading("gpu", f"GPU {s['gpu']:.0f}%" if s["gpu"] is not None else "GPU")
            self.status.config(text=f"프로세스 {len(self.rows)}개   |   "
                                    f"CPU {s['cpu']:.0f}%   메모리 {s['mem_pct']:.0f}%")

    def update_perf(self):
        s = self.sys
        if not s:
            return
        c, hs = self.cards, s["hist"]
        c["cpu"][0].config(text=f"{s['cpu']:.0f}%")
        c["cpu"][1].config(text=self.cpu_name + (f"\n속도 {s['ghz']:.2f} GHz" if s["ghz"] else ""))
        c["cpu"][2].draw(hs["cpu"])
        c["mem"][0].config(text=f"{s['mem_pct']:.0f}%")
        c["mem"][1].config(text=f"사용 중 {fmt_bytes(s['mem_used'])} / 전체 {fmt_bytes(s['mem_total'])}")
        c["mem"][2].draw(hs["mem"])
        c["disk"][0].config(text=f"{s['disk']:.0f}%")
        c["disk"][1].config(text=f"읽기 {fmt_rate(s['rd'])}   쓰기 {fmt_rate(s['wr'])}")
        c["disk"][2].draw(hs["disk"])
        c["net"][0].config(text=fmt_rate(s["up"] + s["down"]))
        c["net"][1].config(text=f"보내기 {fmt_rate(s['up'])}   받기 {fmt_rate(s['down'])}")
        c["net"][2].draw(hs["net"], max(max(hs["net"] or [0]), 100 * 1024))
        c["gpu"][0].config(text=f"{s['gpu']:.0f}%" if s["gpu"] is not None else "N/A")
        c["gpu"][1].config(text=self.gpu.name)
        c["gpu"][2].draw(hs["gpu"])
        up_s = int(time.time() - self.boot)
        self.info_lbl.config(text=(
            f"가동 시간: {up_s // 86400}일 {up_s % 86400 // 3600}시간 {up_s % 3600 // 60}분\n"
            f"코어: {psutil.cpu_count(logical=False)} / 논리 프로세서: {CPU_COUNT}\n"
            f"프로세스: {s['nproc']}개\n"
            f"OS: {platform.system()} {platform.release()} ({platform.version()})\n"
            f"관리자 권한: {'예' if is_admin() else '아니요'}"))


if __name__ == "__main__":
    if not IS_WIN:
        print("이 프로그램은 Windows용입니다.")
        sys.exit(1)
    TaskManager().mainloop()