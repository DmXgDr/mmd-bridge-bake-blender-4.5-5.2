"""Drive only the private MMD instance on its own non-interactive desktop."""
import ctypes as c
import contextlib
from ctypes import wintypes as w
import json
import hashlib
import msvcrt
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from zipfile import ZipFile

import importlib.util
_timing_spec = importlib.util.spec_from_file_location('bridge_timing', Path(__file__).resolve().parents[2]/'core/vmd/bridge_timing.py')
timing = importlib.util.module_from_spec(_timing_spec)
_timing_spec.loader.exec_module(timing)


user = c.WinDLL('user32', use_last_error=True)
kernel = c.WinDLL('kernel32', use_last_error=True)


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = list(args), result
    return fn


handle, ptr, string = w.HANDLE, c.c_void_p, w.LPCWSTR
enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
desktop_new = api(user, 'CreateDesktopW', handle, string, ptr, ptr, w.DWORD, w.DWORD, ptr)
set_desktop = api(user, 'SetThreadDesktop', w.BOOL, handle)
thread_desktop = api(user, 'GetThreadDesktop', handle, w.DWORD)
thread_id = api(kernel, 'GetCurrentThreadId', w.DWORD)
close_desktop = api(user, 'CloseDesktop', w.BOOL, handle)
enum_desktop = api(user, 'EnumDesktopWindows', w.BOOL, handle, enum_proc, w.LPARAM)
enum_children = api(user, 'EnumChildWindows', w.BOOL, handle, enum_proc, w.LPARAM)
window_pid = api(user, 'GetWindowThreadProcessId', w.DWORD, handle, c.POINTER(w.DWORD))
get_class = api(user, 'GetClassNameW', c.c_int, handle, w.LPWSTR, c.c_int)
item = api(user, 'GetDlgItem', handle, handle, c.c_int)
control_id = api(user, 'GetDlgCtrlID', c.c_int, handle)
is_visible = api(user, 'IsWindowVisible', w.BOOL, handle)
is_enabled = api(user, 'IsWindowEnabled', w.BOOL, handle)
is_window = api(user, 'IsWindow', w.BOOL, handle)
show = api(user, 'ShowWindow', w.BOOL, handle, c.c_int)
post = api(user, 'PostMessageW', w.BOOL, handle, w.UINT, w.WPARAM, w.LPARAM)
send_timeout = api(user, 'SendMessageTimeoutW', w.LPARAM, handle, w.UINT, w.WPARAM, w.LPARAM,
                   w.UINT, w.UINT, c.POINTER(c.c_size_t))
wait_process = api(kernel, 'WaitForSingleObject', w.DWORD, handle, w.DWORD)
close = api(kernel, 'CloseHandle', w.BOOL, handle)
exit_code = api(kernel, 'GetExitCodeProcess', w.BOOL, handle, c.POINTER(w.DWORD))
open_process = api(kernel, 'OpenProcess', handle, w.DWORD, w.BOOL, w.DWORD)
terminate = api(kernel, 'TerminateProcess', w.BOOL, handle, w.UINT)


class Startup(c.Structure):
    _fields_ = [('cb', w.DWORD), ('lpReserved', string), ('lpDesktop', string), ('lpTitle', string),
                *[(key, w.DWORD) for key in ('x','y','cx','cy','xc','yc','fill','flags')],
                ('show', w.WORD), ('reserved', w.WORD), ('reserved2', ptr),
                ('stdin', handle), ('stdout', handle), ('stderr', handle)]


class Process(c.Structure):
    _fields_ = [('process', handle), ('thread', handle), ('pid', w.DWORD), ('tid', w.DWORD)]


class Limits(c.Structure):
    _fields_ = [('process_time', c.c_int64), ('job_time', c.c_int64), ('flags', w.DWORD),
                ('min_work', c.c_size_t), ('max_work', c.c_size_t), ('active', w.DWORD),
                ('affinity', c.c_size_t), ('priority', w.DWORD), ('scheduler', w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [('basic', Limits), ('io', c.c_uint64 * 6), ('memory', c.c_size_t * 4)]


create_process = api(kernel, 'CreateProcessW', w.BOOL, string, w.LPWSTR, ptr, ptr, w.BOOL, w.DWORD,
                     ptr, string, c.POINTER(Startup), c.POINTER(Process))
create_job = api(kernel, 'CreateJobObjectW', handle, ptr, string)
set_job = api(kernel, 'SetInformationJobObject', w.BOOL, handle, c.c_int, ptr, w.DWORD)
assign_job = api(kernel, 'AssignProcessToJobObject', w.BOOL, handle, handle)
resume = api(kernel, 'ResumeThread', w.DWORD, handle)
alloc = api(kernel, 'GlobalAlloc', handle, w.UINT, c.c_size_t)
lock = api(kernel, 'GlobalLock', ptr, handle)
unlock = api(kernel, 'GlobalUnlock', w.BOOL, handle)
free = api(kernel, 'GlobalFree', handle, handle)


def checked(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


def send(hwnd, msg, wp=0, lp=0):
    value = c.c_size_t()
    checked(send_timeout(hwnd, msg, wp, lp, 2, 3000, c.byref(value)))
    return value.value


def read(hwnd):
    buf = c.create_unicode_buffer(2048)
    send(hwnd, 13, len(buf), c.addressof(buf))
    return buf.value


def edit(hwnd, value):
    buf = c.create_unicode_buffer(str(value))
    checked(send(hwnd, 12, 0, c.addressof(buf)))


def class_name(hwnd):
    buf = c.create_unicode_buffer(96)
    get_class(hwnd, buf, len(buf))
    return buf.value


def enumerate_windows(function, parent):
    result = []
    callback = enum_proc(lambda hwnd, _: result.append(hwnd) is None)
    function(parent, callback, 0)
    return result


def write_state(job, **state):
    temp = job / 'state.partial'
    temp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    for attempt in range(10):
        try:
            os.replace(temp, job / 'state.json')
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.025)


class NativeExit(RuntimeError):
    """The job's own MMD process exited before publishing its result."""


def composed_session():
    """Only prefer the tested hidden-window path on a composed local desktop.
    This is a startup hint. The per-process window still has to prove that it
    is cloaked before ShowWindow; otherwise launch tries the other backend.
    """
    try:
        if sys.getwindowsversion().build < 17763:
            return False
        metric=api(user,'GetSystemMetrics',c.c_int,c.c_int)
        if metric(0x1000):  # SM_REMOTESESSION
            return False
        composed=w.BOOL()
        query=api(c.WinDLL('dwmapi',winmode=0x800),'DwmIsCompositionEnabled',w.LONG,c.POINTER(w.BOOL))
        return query(c.byref(composed))==0 and bool(composed.value)
    except (AttributeError,OSError,ValueError):
        return False


class Host:
    def __init__(self, job, parent):
        self.job = job
        self.parent = checked(open_process(0x100000, False, parent))
        self.parent_pid = parent
        self.request_pipe = self.parked = None
        self.warm_hit = False
        self.desktop = self.group = None
        self.process = Process()
        self.original = thread_desktop(thread_id())
        self.phase = ''
        self.retrying = False
        self.prefer_compat = False
        self.capture_path = 3
        self.capture_stats = {}
        self.last_progress = None
        self.recording_status = ''

    def check_cancel(self):
        if wait_process(self.parent,0)==0:
            (self.job/'abandoned').touch()
            raise InterruptedError('Blender 已关闭')
        if (self.job/'cancel').exists() or (self.job/'abandoned').exists():
            raise InterruptedError('已取消烘焙')

    def status(self, text, **details):
        self.phase = text
        if self.retrying:
            text = '重新启动后台 MMD · ' + text
        print(text, flush=True)
        write_state(self.job, message=text, **details)

    def start(self, runtime, private):
        name = None
        os.environ['MMD_TOOLS_PRIVATE_BAKE'] = '2' if private else '1'
        if private:
            name = 'MMDTools-' + uuid.uuid4().hex
            self.desktop = checked(desktop_new(name, None, None, 0, 0xc7, None))
            checked(set_desktop(self.desktop))
        self.group = checked(create_job(None, None))
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        checked(set_job(self.group, 9, c.byref(limits), c.sizeof(limits)))
        startup = Startup()
        startup.cb, startup.lpDesktop = c.sizeof(startup), name
        if not self.desktop:
            startup.flags, startup.show = 1, 0
        exe = str(runtime / 'MikuMikuDance_CHS.exe')
        # A GUI process started from Blender has no console. Embedded CPython
        # and legacy AVI codecs must still receive three valid standard handles.
        with open(os.devnull,'rb') as stdin, (self.job/'native.log').open('ab') as log, \
                os.fdopen(os.dup(log.fileno()), 'ab') as errors:
            startup.stdin = msvcrt.get_osfhandle(stdin.fileno())
            startup.stdout = msvcrt.get_osfhandle(log.fileno())
            # Native libraries can close or redirect either standard stream.
            # Give them independent handles to the same log.
            startup.stderr = msvcrt.get_osfhandle(errors.fileno())
            startup.flags |= 0x100
            for h in (startup.stdin, startup.stdout, startup.stderr):
                os.set_handle_inheritable(h, True)
            checked(create_process(exe, c.create_unicode_buffer('"'+exe+'"'), None, None, True, 4,
                                   None, str(runtime), c.byref(startup), c.byref(self.process)))
        checked(assign_job(self.group, self.process.process))
        if resume(self.process.thread) == 0xffffffff:
            raise c.WinError(c.get_last_error())

    def stop_process(self):
        self.parked = None
        if self.process.process:
            terminate(self.process.process, 0)
            wait_process(self.process.process, 5000)
        for h in (self.process.thread, self.process.process, self.group):
            if h:
                close(h)
        self.process, self.group = Process(), None
        if self.desktop:
            checked(set_desktop(self.original))
            close_desktop(self.desktop)
            self.desktop = None

    def close(self):
        try:
            self.stop_process()
        finally:
            if self.parent:
                close(self.parent)
                self.parent = None

    def windows(self, cls=None, visible=True):
        result = []
        for h in enumerate_windows(enum_desktop, self.desktop or self.original):
            pid = w.DWORD()
            window_pid(h, c.byref(pid))
            if pid.value == self.process.pid and (cls is None or class_name(h) == cls) and (not visible or is_visible(h)):
                result.append(h)
        return result

    def wait(self, predicate, seconds=60):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.request_pipe is not None:
                queued=self.request_pipe.check()
                if queued and (queued/'cancel').exists():
                    raise InterruptedError('已取消烘焙')
            self.check_cancel()
            if self.last_progress is not None and time.monotonic()-self.last_progress>120:
                raise TimeoutError('后台 MMD 超过两分钟没有产生新帧')
            if wait_process(self.process.process, 0) == 0:
                code = w.DWORD()
                exit_code(self.process.process, c.byref(code))
                detail = self.phase
                if self.recording_status:
                    detail += ' / ' + self.recording_status
                raise NativeExit('后台 MMD 已提前退出（0x%08X）：%s' % (code.value, detail))
            try:
                value = predicate()
            except OSError as error:
                # Windows may mark the MMD UI thread busy while it loads a large
                # model or renders a frame. Recheck its process and our deadline.
                if error.winerror not in (1400, 1460):
                    raise
                value = None
            if value:
                return value
            # React promptly to startup and import dialogs. Keep normal capture
            # polling light; do not spin during a long model load.
            time.sleep(.02 if self.last_progress is None and deadline-time.monotonic()>seconds-2 else .08)
        raise TimeoutError(self.phase + '超时')

    def load_file(self, path, ready):
        # Use the same Unicode file-drop entry point as dragging onto MMD.
        payload = struct.pack('<IiiII', 20, 0, 0, 0, 1) + (str(path)+'\0\0').encode('utf-16-le')
        # Completed after the native Unicode drop handler returns, not upon posting.
        before=send(self.main,0x843e,3)
        blob = checked(alloc(0x42, len(payload)))
        try:
            address = checked(lock(blob))
            c.memmove(address, payload, len(payload))
            unlock(blob)
            checked(post(self.main, 0x233, blob, 0))
        except Exception:
            free(blob)
            raise
        def confirm():
            for dlg in self.windows('#32770'):
                title = read(dlg)
                if title == 'Microsoft Visual C++ Runtime Library':
                    raise RuntimeError('后台 MMD 载入文件时出现运行库错误')
                print('MMD dialog:', title, flush=True)
                button = item(dlg, 6) or item(dlg, 1)
                if button and is_enabled(button):
                    post(button, 0xf5, 0, 0)
                return False
            return is_enabled(self.main) and send(self.main,0x843e,3)!=before and (ready is None or ready())
        self.wait(confirm, 180)

    def main_window(self):
        for dialog in self.windows('#32770'):
            parts = [read(dialog)]
            for control in enumerate_windows(enum_children, dialog):
                if class_name(control) == 'Static':
                    parts.append(read(control))
            raise RuntimeError('MMD 启动对话框：' + ' '.join(filter(None, parts))[:500])
        return next(iter(self.windows('Polygon Movie Maker', False)), None)

    def launch(self, runtime):
        errors = []
        modes = ((True, '独立桌面'), (False, '兼容模式'))
        # Avoid a failed device creation on a second desktop for the common local case.
        # Still try the other mode if the first cannot initialize or stay hidden.
        prefer_hidden = self.prefer_compat or composed_session()
        if prefer_hidden:
            modes = modes[::-1]
        d3d_failed = False
        for private, mode in modes:
            try:
                self.status('启动后台 MMD（%s）' % mode, startup=True)
                self.start(runtime, private)
                self.status('等待 MMD 主窗口（%s）' % mode, startup=True)
                self.main = self.wait(self.main_window, 30)
                if not private:
                    get_cloak = api(c.WinDLL('dwmapi'), 'DwmGetWindowAttribute', w.LONG, handle, w.DWORD, ptr, w.DWORD)
                    def cloaked():
                        value = w.DWORD()
                        return get_cloak(self.main, 14, c.byref(value), c.sizeof(value)) == 0 and value.value
                    self.status('确认 MMD 后台窗口已隐藏', startup=True)
                    self.wait(cloaked, 12)
                    show(self.main, 4)
                # A hidden MMD can finish building its controls after the
                # first ShowWindow. Wait for them only once it is cloaked.
                self.status('等待 MMD 操作面板（%s）' % mode, startup=True)
                self.wait(lambda: self.main_window() and item(self.main, 435), 30)
                self.prefer_compat = not private and (prefer_hidden or d3d_failed)
                return
            except InterruptedError:
                raise
            except (OSError, RuntimeError) as error:
                if private and 'Direct3D::Init CreateDevice Failed!' in str(error):
                    d3d_failed = True
                errors.append('%s：%s' % (mode, error))
                print(errors[-1], flush=True)
                if self.process.pid:
                    windows = [(class_name(h), bool(is_visible(h)), bool(item(h, 435)))
                               for h in self.windows(visible=False)]
                    print('MMD PID', self.process.pid, 'windows (class, visible, controls ready):', windows, flush=True)
                self.stop_process()
                if (self.job/'cancel').exists() or wait_process(self.parent, 0) == 0:
                    raise InterruptedError('已取消烘焙')
        raise RuntimeError('后台 MMD 启动失败。' + '。'.join(errors))

    def open_panel(self):
        checked(post(self.main, 273, 0x5b70, 0))
        return self.wait(lambda: next((h for h in self.windows('#32770') if item(h, 23409)), None))

    def set_capture_size(self):
        self.status('设置临时 AVI 尺寸')
        checked(post(self.main, 273, 212, 0))
        def size_dialog():
            for h in self.windows('#32770'):
                edits = [child for child in enumerate_windows(enum_children, h) if class_name(child) == 'Edit']
                if len(edits) == 2:
                    return h, edits
        dlg, fields = self.wait(size_dialog)
        for field in fields:
            edit(field, 8 if self.capture_path==3 else 32)
        checked(post(item(dlg, 1), 0xf5, 0, 0))
        self.wait(lambda: not is_window(dlg))

    def prepare(self,runtime,model):
        self.launch(runtime)
        self.wait(lambda: send(self.main,0x843e)==0x5142,12)
        if send(self.main,0x843e,4,self.capture_path)!=1:
            raise RuntimeError('后台 MMD 桥版本不匹配')
        if send(self.main,0x843e,1)!=1:
            raise RuntimeError('无法暂停 MMD 物理，已停止烘焙')
        self.status('载入模型')
        self.load_file(model, lambda: send(item(self.main,436),0x147)==1)

    def accept(self,model):
        if not self.parked or model.name!='physics.pmx':
            return False
        try:
            with model.open('rb') as stream:
                if digest_stream(stream)!=self.prepared_hash:
                    return False
            # The private file is also opened by QuickVMD during export. Check
            # both copies rather than trusting only the preloader's old digest.
            with (self.parked/'UserFile/Model/physics.pmx').open('rb') as stream:
                if digest_stream(stream)!=self.prepared_hash:
                    return False
            if wait_process(self.process.process,0)!=258:
                return False
            owner=w.DWORD()
            window_pid(self.main,c.byref(owner))
            if not (owner.value==self.process.pid and is_window(self.main) and is_enabled(self.main) and
                    send(self.main,0x843e,2,0)==1 and send(item(self.main,436),0x147)==1 and
                    send(item(self.main,436),0x146)==2 and send(self.main,0x843e,3)==1):
                return False
            if any((self.parked/'out').glob('*.vmd')):
                return False
            return True
        except OSError:
            return False

    def bake(self, runtime, model, motion, tail, rate):
        self.check_cancel()
        self.recording_status = ''
        self.warm_hit = self.parked==runtime
        if not self.warm_hit:
            self.prepare(runtime,model)
        else:
            self.parked=None
            self.status('已准备好原模型')
        self.status('载入 VMD 动作')
        self.load_file(motion, None)
        self.status('准备烘焙')
        panel = self.open_panel()
        def capture_size():
            label = item(panel, 23422)
            return read(label).split()[-3:] if label else []
        side = '8' if self.capture_path==3 else '32'
        if capture_size() != [side,'×',side]:
            checked(post(panel, 0x10, 0, 0))
            self.wait(lambda: not is_window(panel))
            self.set_capture_size()
            panel = self.open_panel()
            effective = capture_size()
            if effective != [side,'×',side]:
                raise ValueError('后台 MMD 没有接受临时 AVI 尺寸')
        # Verify the controls the bridge will actually use, including defaults
        # carried by older bundled INIs.
        for field, value in ((23419, rate), (23418, rate), (23410, tail), (23417, 0)):
            edit(item(panel, field), value)
        if any(float(read(item(panel, ident))) != rate for ident in (23418, 23419)):
            raise ValueError('后台桥没有接受采样帧率')
        last = int(read(item(panel, 23409)))
        if last < 0:
            raise ValueError('MMD 无法读取动作末帧')
        self.status('烘焙第 0–%d 帧' % (last + tail))
        self.wait(lambda: is_enabled(item(panel, 1)))
        checked(post(item(panel, 1), 0xf5, 0, 0))
        self.last_progress=time.monotonic()
        next_query, observed = 0., 0
        def completed():
            nonlocal next_query, observed
            # QuickVMD validates each staged VMD, then publishes it into the
            # private out directory with a non-replacing atomic rename.
            result = next((runtime / 'out').glob('*.vmd'), None)
            if result:
                return result
            now=time.monotonic()
            if now>=next_query:
                next_query=now+0.6
                ticks=send(self.main,0x843e,5,0)
                if ticks>observed:
                    self.last_progress=now
                    observed=ticks
                if send(self.main,0x843e,6):
                    raise RuntimeError('后台无法导出 VMD，请检查模型骨骼名称和临时目录')
            status = read(item(panel, 23413))
            if status and status != self.recording_status:
                self.recording_status = status
                print('QuickVMD:', status, flush=True)
            if is_enabled(item(panel, 1)) and status and not any(s in status for s in ('核对', '准备', '同步', '回到', '已导出')):
                raise RuntimeError(status)
        try:
            result = self.wait(completed, max(300, 120 + (last + tail) * 8))
        except RuntimeError:
            result = next((runtime/'out').glob('*.vmd'),None)
            if not result:
                raise
        finally:
            self.last_progress=None
        self.check_cancel()
        stats={'mode': self.capture_path, 'expected':(last+tail+1)*rate//30}
        try:
            # Counters are for diagnostics. Native delivery already checked the
            # entire sample sequence and validated the closed VMD.
            for j,name in enumerate(('ticks','direct','readbacks','black','stretches','draws','begins','clears',
                                     'width','height','format','no_stretch')):
                stats[name]=send(self.main,0x843e,5,j)
            stats['early_presents']=send(self.main,0x843e,5,17)
        except OSError:
            pass
        self.capture_stats=stats
        print('QuickVMD capture:',stats,flush=True)
        return result, last+tail


def morph_section(data):
    if not data.startswith(b'Vocaloid Motion Data 0002'):
        raise ValueError('无效的 VMD 2 文件头')
    start = 54 + struct.unpack_from('<I', data, 50)[0] * 111
    if start == len(data):  # older bone-only writers omit all trailing sections
        return start, start
    end = start + 4 + struct.unpack_from('<I', data, start)[0] * 23
    if end > len(data):
        raise ValueError('VMD 表情轨道不完整')
    return start, end


def model_header(path):
    with path.open('rb') as stream:
        if path.suffix.lower() == '.pmd':
            if stream.read(3) != b'Pmd':
                raise ValueError('无效的 PMD 文件头')
            stream.read(4)
            return stream.read(20)
        if stream.read(4) != b'PMX ':
            raise ValueError('无效的 PMX 文件头')
        stream.read(4)
        options = stream.read(stream.read(1)[0])
        size = struct.unpack('<i', stream.read(4))[0]
        if not 0 <= size <= 1048576:
            raise ValueError('无效的 PMX 模型名长度')
        text = stream.read(size).decode('utf-8' if options[0] else 'utf-16-le')
        name = text.encode('cp932', 'replace')[:20].decode('cp932', 'ignore').encode('cp932')
        return name.ljust(20, b'\0')


def publish(write_vmd, model, motion, fallback, check=None):
    stem = model.stem + motion.parent.name
    for folder in dict.fromkeys((motion.parent, Path(fallback))):
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.mmdbridge-', suffix='.tmp', delete=False) as stream:
                staging = Path(stream.name)
                write_vmd(stream)
            index = 0
            while True:
                if check:check()  # cancellation boundary immediately before the atomic commit
                suffix = (' (%d)' % index) if index else ''
                path = folder / (stem[:200] + suffix + '.vmd')
                try:
                    staging.rename(path)  # atomic, fails on collision on Windows
                    return path
                except FileExistsError:
                    index += 1
        except InterruptedError:
            raise
        except OSError:
            if folder == Path(fallback):
                raise
        finally:
            if staging:
                staging.unlink(missing_ok=True)


def bounded_bones(block, last):
    """Keep runs of native bone records as views, including one key for an idle tail."""
    count = len(block) // 111
    if last is None:
        return count, [block]
    runs = []
    start = 0
    latest = -1
    for index, (tick,) in enumerate(struct.iter_unpack('<15xI92x', block)):
        if tick > last:
            offset = index * 111
            if start < offset:
                runs.append(block[start:offset])
            start = offset + 111
            count -= 1
        elif tick > latest:
            latest, final_offset = tick, index * 111
    if start < len(block):
        runs.append(block[start:])
    if 0 <= latest < last:
        final = block[final_offset:final_offset + 111]
        runs.extend((final[:15], struct.pack('<I', last), final[19:]))
        count += 1
    return count, runs


def bounded_properties(props, last, has_bones):
    if last is None:
        return props
    retained = []
    latest, visible = -1, 1
    for rec in props:
        tick, = struct.unpack_from('<I', rec)
        if tick <= last:
            retained.append(rec)
            if tick >= latest:
                latest, visible = tick, rec[4]
    if not has_bones and last and latest < last:
        # Property records carry only changed IK switches. Extending the clip
        # needs just the current visibility, including when no event precedes it.
        retained.append(struct.pack('<IBI', last, visible, 0))
    return retained


def finalize(output, source, model, motion, result, fallback, source_rate=30, output_rate=30, last=None,
             preroll=0, header_name=None, checksum=None, check=None):
    raw = output.read_bytes()
    header = raw[:30] + (model_header(model) if header_name is None else header_name)
    blocks, props = timing.trimmed_tracks(raw, preroll * output_rate // 30)
    del raw
    count, bone_runs = bounded_bones(blocks[0], last)
    props = bounded_properties(props, last, count > 0)
    x, y = morph_section(source)
    morph = source[x:y] if x != y else bytes(4)
    if source_rate != output_rate:
        morph = timing.counted(timing.morph_times(morph[4:],source_rate,output_rate),23)
    header += struct.pack('<I', count)

    parts = [header, *bone_runs, morph]
    for block, stride in zip(blocks[2:], (61, 28, 9)):
        parts.extend((struct.pack('<I', len(block) // stride), block))
    parts.append(struct.pack('<I', len(props)))
    parts.extend(props)
    if checksum is not None:
        for part in parts:
            checksum.update(part)
    def write_vmd(stream):
        if check:check()
        stream.writelines(parts)
        if check:check()
    if fallback:
        # Stage on the destination volume. A full-size VMD only needs one write,
        # even when the worker's temporary directory lives on a different drive.
        print('保存 VMD',flush=True)
        return publish(write_vmd, model, motion, fallback, check)
    with result.open('xb') as stream:
        write_vmd(stream)
    return result


def blender_helper(job,config,host,script,*args):
    helper = Path(__file__).with_name(script)
    command = [config['blender'], '-b', '--factory-startup', '-noaudio', '--python-exit-code', '1',
               '--python', str(helper), '--', *map(str,args)]
    run_helper(job, host, command)


def run_helper(job, host, command):
    with subprocess.Popen(command, cwd=job, creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            while True:
                if (job/'cancel').exists() or wait_process(host.parent, 0) == 0:
                    raise InterruptedError('已取消烘焙')
                try:
                    process.wait(timeout=.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise ValueError(host.phase+'失败，请检查 Blender 控制台')
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()


def prepare_model(model, runtime, job, config, host):
    target = runtime / 'UserFile/Model/model.pmx'
    if model.suffix.lower() == '.pmx':
        return capture_model(model, target)
    host.status('后台转换 PMD 模型')
    helper = Path(__file__).with_name('prepare_pmd.py')
    run_helper(job, host, [sys.executable, '-I', '-B', '-X', 'utf8', str(helper), str(model), str(target)])
    staged = capture_model(target, target)
    if staged != target:
        target.unlink()
    return staged


def capture_model(source, full):
    from core.pmx import InvalidFileError
    from core.pmx.bake_mesh import IncompatiblePhysics, name_private_copy, physics_only
    try:
        data = physics_only(source)
    except (InvalidFileError, ValueError, struct.error):
        data = None
    if data is None:
        with source.open('rb') as stream:
            if stream.read(8) == b'PMX ' + struct.pack('<f', 2.1):
                raise IncompatiblePhysics('无法安全读取这个 PMX 2.1 的物理数据，请使用该角色的 MMD 版 PMX')
        if source != full:
            shutil.copyfile(source, full)
        name_private_copy(full)
        return full
    reduced = full.with_name('physics.pmx')
    reduced.write_bytes(data)
    return reduced


def verified_capture(host, runtime, model, motion, tail, rate):
    result,last=host.bake(runtime,model,motion,tail,rate)
    with result.open('rb') as stream:
        header=stream.read(54)
    if len(header)!=54 or not header.startswith(b'Vocaloid Motion Data 0002'):
        raise ValueError('后台 MMD 导出的 VMD 文件头不完整')
    count=struct.unpack_from('<I',header,50)[0]
    if result.stat().st_size<54+111*count+4:
        raise ValueError('后台 MMD 导出的骨骼数据不完整')
    if not count:
        with motion.open('rb') as stream:
            stream.seek(50)
            if int.from_bytes(stream.read(4),'little'):
                raise ValueError('后台 MMD 导出的 VMD 没有骨骼关键帧')
    stats=host.capture_stats
    if stats.get('mode')==3 and 'direct' in stats and stats['direct']!=stats['expected']:
        raise ValueError('后台 MMD 采样帧数不完整')
    return result,last


def record_model(host, runtime, model, motion, tail, rate):
    try:
        return verified_capture(host,runtime,model,motion,tail,rate)
    except InterruptedError:
        raise
    except (RuntimeError, OSError, ValueError) as error:
        host.check_cancel()
        # Never retry an ordinary bad input before the MMD process even starts.
        if not host.process.pid or host.retrying or host.capture_path==0:
            raise
        print('QuickVMD: fallback to normal recording:',type(error).__name__,error,flush=True)
    # Retry once, in a clean instance. No partially written AVI or VMD, stale
    # UI state, or physics results from the first attempt are accepted.
    host.retrying=True
    host.last_progress=None
    host.capture_path=0
    host.capture_stats={}
    host.stop_process()
    host.check_cancel()
    host.status('正在使用兼容方式重新烘焙')
    retry=host.job/'retry'
    fresh=retry/'UserFile/Model'/model.name
    stage_host(retry,tail,32)
    shutil.copyfile(model,fresh)
    host.check_cancel()
    return verified_capture(host,retry,fresh,motion,tail,rate)


def cache_motion(source, directory):
    directory = Path(directory)
    path = directory / (hashlib.sha256(source).hexdigest() + '.vmd')
    if not path.is_file():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
            staged = Path(temp.name)
        try:
            staged.write_bytes(source)
            try:
                os.replace(staged, path)
            except PermissionError:
                # Another Blender can publish and open the identical file first.
                if not path.is_file():
                    raise
        finally:
            staged.unlink(missing_ok=True)
    return str(path)


def stage_runtime(archive, runtime, side=8):
    # This is a fresh embedded Python per bake. Its standard library is
    # importable from python312.zip, without hundreds of transient .py files.
    runtime.mkdir(exist_ok=True)
    if 'python312.zip' in archive.namelist():
        archive.extractall(runtime)
    else:  # A preceding build or a source checkout with a loose Lib directory.
        with ZipFile(runtime / 'python312.zip', 'w') as stdlib:
            for info in archive.infolist():
                if info.filename.startswith('Lib/') and info.filename.endswith('.py'):
                    stdlib.writestr(info.filename[4:], archive.read(info))
                else:
                    archive.extract(info, runtime)
    # In the bundled MMD 9.32 settings these two lines are the project
    # render dimensions. Unrecognized layouts use the panel dialog fallback.
    settings = runtime / 'Data/mmconfig.ini'
    if settings.is_file():
        lines = settings.read_bytes().splitlines(keepends=True)
        if [line.strip() for line in lines[:7]] == [b'0', b'0', b'1920', b'1080', b'1', b'640', b'360']:
            for index in (5, 6):
                lines[index] = str(side).encode('ascii') + lines[index][len(lines[index].rstrip(b'\r\n')):]
            settings.write_bytes(b''.join(lines))


def digest_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


class PreviousBakeUnavailable(Exception):
    pass


def reuse_bake(previous, key, model, motion, fallback, job, check=None):
    if (not isinstance(previous,dict) or previous.get('key')!=key or
            not isinstance(previous.get('path'),str) or not isinstance(previous.get('digest'),str)
            or type(previous.get('end')) is not int or previous['end']<0):
        return None
    def copy_verified(destination):
        try:
            stream = open(previous['path'], 'rb')
        except OSError as error:
            raise PreviousBakeUnavailable from error
        digest = hashlib.sha256()
        with stream:
            while True:
                try:
                    chunk = stream.read(1024 * 1024)
                except OSError as error:
                    raise PreviousBakeUnavailable from error
                if not chunk:
                    break
                if check:check()
                digest.update(chunk)
                destination.write(chunk)
        if digest.hexdigest() != previous['digest']:
            raise PreviousBakeUnavailable
        if (job / 'cancel').exists():
            raise InterruptedError('已取消烘焙')
    try:
        return publish(copy_verified, model, motion, fallback, check)
    except PreviousBakeUnavailable:
        return None


def run(job, prepared=None):
    config = json.loads((job / 'request.json').read_text('utf-8'))
    # Keep dialogs for missing media or an abnormal host exit off the desktop.
    set_error_mode = api(kernel, 'SetErrorMode', w.UINT, w.UINT)
    old_mode = set_error_mode(0)
    set_error_mode(old_mode | 0x0001 | 0x0002 | 0x8000)
    runtime = job / 'runtime'
    temporary = job / 'temp'
    temporary.mkdir()
    os.environ['TMP'] = os.environ['TEMP'] = str(temporary)
    host = prepared or Host(job,config['parent'])
    if host.parent_pid!=config['parent']:
        raise ValueError('烘焙请求来自其他工程')
    if not host.parked:
        host.prefer_compat=config.get('prefer_compat') is True
    delivered = False
    clean_exit = True
    try:
        host.check_cancel()
        host.status('准备 MMDBridge')
        (runtime / 'UserFile/Model').mkdir(parents=True)
        # Mode 1 preserves group/bone morphs; original controls can be copied
        # exactly at the native 30 fps, including deliberately redundant keys.
        motion = Path(config['motion'])
        cache, credit = '', 0
        if config.get('edit'):
            host.status('正在将 Blender 中的角色动作导出为 VMD')
            blender_helper(job,config,host,'prepare_motion.py',job)
        host.check_cancel()
        print('校验动作',flush=True)
        source = Path(config.get('input',motion)).read_bytes()
        original_size=len(source)
        if config.get('edit'):
            settings = config['edit']
            end = json.loads((job/'snapshot-end.json').read_text('utf-8'))/2
            if settings['previous_end'] >= 0 and abs(end-settings['previous_end']) <= .5:
                credit = min(settings['previous_tail'],config['tail'])
                config['tail'] -= credit
            # Only a caller retaining a separate cut-edit source needs a persistent copy.
            if config.get('cut_from_edit_cache') and settings.get('cache'):
                cache = cache_motion(source, settings['cache'])
        if not config.get('include_morphs', True):
            start_morph, end_morph = morph_section(source)
            if end_morph > start_morph + 4:
                source = source[:start_morph] + bytes(4) + source[end_morph:]
        source_rate, rate = config.get('source_rate',30), config.get('rate',30)
        preroll = int(config.get('preroll', timing.DEFAULT_PREROLL))
        model = Path(config['model'])
        # MMD 9.32's legacy file loader does not reliably round-trip Japanese
        # filenames on a Chinese Windows code page. Physics uses the model data.
        # Import the same PMX codec as Blender in this isolated worker.
        addon_path = str(Path(__file__).resolve().parents[2])
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        print('准备原模型',flush=True)
        staged_model = prepare_model(model, runtime, job, config, host)
        print('Capture PMX:', staged_model.name, flush=True)
        header_name = model_header(model)
        # Retain the authored cut keys for this import, including on reuse.
        cut_source = ''
        if config.get('cut_from_edit_cache'):
            cut_source = cache or config['input']
        elif config.get('cut_cache'):
            cut_source = cache_motion(source, config['cut_cache'])
        # Edited actions are matched only after Blender exports the full current snapshot.
        reusable = bool(config.get('fallback') and (config.get('file_import') or config.get('edit')))
        published, last_bake = None, None
        if reusable:
            with staged_model.open('rb') as stream:
                model_hash = digest_stream(stream)
            key = ['stable-avi-v1',model_hash, header_name.hex(), hashlib.sha256(source).hexdigest(),
                   source_rate, rate, preroll, config['tail']]
            previous = config.get('previous_bake')
            published = reuse_bake(previous, key, model, motion, config['fallback'], job, host.check_cancel)
            if published:
                last_native = previous['end']
                last_bake = dict(previous, path=str(published))
        reused = published is not None
        if not reused:
            if (job/'cancel').exists() or wait_process(host.parent,0)==0:
                raise InterruptedError('已取消烘焙')
            if host.accept(staged_model):
                actual_runtime=host.parked
                actual_model=actual_runtime/'UserFile/Model/physics.pmx'
            else:
                if host.process.pid:
                    host.stop_process()
                actual_runtime,actual_model=runtime,staged_model
                stage_host(runtime,config['tail'])
            native = timing.native_input(source,source_rate)
            if preroll:
                native = timing.with_preroll(native, preroll)
            snapshot = job / 'input.vmd'
            with snapshot.open('wb') as stream:
                stream.write(native[:30] + model_header(staged_model))
                stream.write(memoryview(native)[50:])
            del native
            # finalize() restores the original morphs. The temporary VMD need not duplicate them.
            os.environ['MMD_TOOLS_RESTORE_SOURCE_MORPHS'] = '1'
            output, last_native = record_model(host, actual_runtime, actual_model, snapshot, config['tail'], rate)
            if last_native - config['tail'] < preroll:
                raise ValueError('MMD 未读到完整的预热动作')
            last_native -= preroll
            if (job / 'cancel').exists():
                raise InterruptedError('已取消烘焙')
            checksum = hashlib.sha256() if reusable else None
            print('处理烘焙结果',flush=True)
            published = finalize(output, source, model, motion, job / 'result.vmd', config.get('fallback'),
                                 source_rate, rate, last_native*rate//30, preroll, header_name, checksum, check=host.check_cancel)
            if reusable:
                last_bake = dict(key=key, digest=checksum.hexdigest(), path=str(published), end=last_native, input_size=original_size)
        write_state(job, message='已复用上次的物理烘焙' if reused else '烘焙完成', done=True,
                    prefer_compat=host.prefer_compat, prepared_model=host.warm_hit,
                    capture=host.capture_stats, recovered=host.retrying,
                    output=str(published), end=last_native, cache=cache, credit=credit,
                    cut_source=cut_source, file_bake=last_bake, reused=reused)
        delivered = True
        if config.get('allow_preload') and not reused and not host.retrying:
            remember_model(job,staged_model,host.prefer_compat)
    finally:
        try:
            host.close()
        except Exception:
            if not delivered:
                raise
            # The published file and its metadata are already committed. A
            # cleanup failure still belongs in the worker log and exit status.
            traceback.print_exc()
            clean_exit = False
        finally:
            shutil.rmtree(runtime, ignore_errors=True)
            shutil.rmtree(job/'retry',ignore_errors=True)
            shutil.rmtree(temporary, ignore_errors=True)
    return clean_exit


def stage_host(runtime,tail,side=8):
    with ZipFile(Path(__file__).with_name('runtime.zip')) as archive:
        stage_runtime(archive, runtime, side)
    for name in ('Model','Motion','Accessory','Pose','Wave'):
        (runtime/'UserFile'/name).mkdir(parents=True,exist_ok=True)
    (runtime/'out').mkdir(exist_ok=True)
    ini = runtime/'mmdbridge_settings'/'MikuMikuDance_CHS.exe.ini'
    with ini.open('ab') as f:
        f.write(('\r\n[QuickVMD]\r\nUseMotionFolder=0\r\nCloseAfterSuccess=0\r\nTailFrames=%d\r\n'%tail).encode('ascii'))
    os.environ['MMD_TOOLS_RESTORE_SOURCE_MORPHS'] = '1'


def remember_model(job, staged, compat):
    # A single, disposable, physics-only prediction for this exact Blender process.
    if staged.name != 'physics.pmx' or (job/'cancel').exists():
        return
    try:
        if staged.stat().st_size > 64*1024*1024:
            return
        partial=job/'next.partial'
        shutil.copyfile(staged, partial)
        if compat:
            (job/'compat').touch()
        partial.replace(job/'next.pmx')
    except OSError:
        pass


class RequestPipe:
    """One folder via the Blender parent's anonymous stdin pipe. Not addressable by other sessions."""
    def __init__(self,root,parent):
        self.handle=msvcrt.get_osfhandle(sys.stdin.fileno())
        self.peek=api(kernel,'PeekNamedPipe',w.BOOL,handle,ptr,w.DWORD,ptr,c.POINTER(w.DWORD),ptr)
        self.root,self.parent=root,parent
        self.start=time.monotonic()
        self.job=None

    def check(self):
        if self.job is not None:
            return self.job
        available=w.DWORD()
        if not self.peek(self.handle,None,0,None,c.byref(available),None):
            raise InterruptedError('工程已关闭')
        if available.value:
            data=sys.stdin.buffer.readline(3073)
            if not data.endswith(b'\n') or len(data)>3072:
                raise InterruptedError('无效的后台请求')
            path=Path(data[:-1].decode('utf-8'))
            if (not path.is_absolute() or path.parent.resolve()!=self.root.parent.resolve() or
                    not path.name.startswith('mmdtools-bridge-') or not (path/'request.json').is_file() or
                    path.resolve().parent!=self.root.parent.resolve()):
                raise InterruptedError('无效的烘焙目录')
            self.job=path
            return path
        if time.monotonic()-self.start >= 60:
            raise InterruptedError('预备时间已结束')
        return None


def standby(root,parent,compat):
    if (not root.name.startswith('mmdtools-next-') or not root.is_absolute() or
            root.resolve()!=root.parent.resolve()/root.name or not (root/'physics.pmx').is_file()):
        raise ValueError('Invalid spare directory')
    pipe=RequestPipe(root,parent)
    host=None
    job=None
    try:
        setmode=api(kernel,'SetErrorMode',w.UINT,w.UINT)
        setmode(setmode(0)|0x8003)
        os.environ['TMP']=os.environ['TEMP']=str(root/'temp')
        (root/'temp').mkdir()
        runtime=root/'runtime'
        model=runtime/'UserFile/Model/physics.pmx'
        host=Host(root,parent)
        host.prefer_compat=compat
        host.request_pipe=pipe
        try:
            pipe.check()
            stage_host(runtime,0)
            (root/'physics.pmx').replace(model)
            with model.open('rb') as stream:
                host.prepared_hash=digest_stream(stream)
            host.prepare(runtime,model)
            if send(host.main,0x843e,2,1)!=1:
                raise RuntimeError('无法暂停预览')
            host.parked=runtime
            (root/'ready').touch()
        except InterruptedError:
            if not pipe.job:
                return 0
            host.stop_process()
        except Exception:
            # A speculative startup failure must not abort the next real bake.
            host.stop_process()
            (root/'unavailable').touch()
        while True:
            if wait_process(host.parent,0)==0:
                return 0
            job=pipe.check()
            if job:break
            time.sleep(.07)
        host.request_pipe=None
        host.job=job
        with (job/'worker.log').open('a',encoding='utf-8') as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            return dispatch(job,host)
    except InterruptedError:
        return 0
    finally:
        if host:host.close()
        shutil.rmtree(root,ignore_errors=True)


def dispatch(folder, prepared=None):
    try:
        return 0 if run(folder,prepared) else 1
    except Exception as error:
        traceback.print_exc()
        if folder.is_dir():
            write_state(folder, message=str(error), error=True)
        return 1
    finally:
        if (folder/'abandoned').exists() and folder.name.startswith('mmdtools-bridge-'):
            shutil.rmtree(folder,ignore_errors=True)


if __name__=='__main__':
    if sys.argv[1]=='--next':
        sys.exit(standby(Path(sys.argv[2]),int(sys.argv[3]),sys.argv[4]=='1'))
    sys.exit(dispatch(Path(sys.argv[1])))
