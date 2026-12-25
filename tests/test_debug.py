import contextlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import piny_debug as d

class ProtocolTests(unittest.TestCase):
    def test_mi_nested_registers(self):
        kind, data = d.parse_mi('7^done,register-values=[{number="0",value="0x1234"},{number="15",value="0x8000120"}]')
        self.assertEqual(kind, 'done')
        self.assertEqual(data['register-values'][1], {'number': '15', 'value': '0x8000120'})
    def test_mi_error_and_escaping(self):
        kind, data = d.parse_mi(r'2^error,msg="bad \\"')
        self.assertEqual(kind, 'error')
        self.assertEqual(data['msg'], 'bad \\')
    def test_mi_names(self):
        self.assertEqual(d.parse_mi('1^done,register-names=["r0","","pc"]')[1]['register-names'], ['r0','','pc'])
    def test_mi_rejects_malformed(self):
        with self.assertRaises(ValueError): d.parse_mi('1^done,bad=[{')
    def test_tcl_quotes_windows_path(self):
        self.assertEqual(d.tcl_word('E:/a b/file.elf'), '{E:/a b/file.elf}')
        for bad in ['a} ; reset', 'a\nreset', 'a\\b']:
            with self.assertRaises(ValueError): d.tcl_word(bad)
    def test_safe_symbol_only(self):
        for symbol in ['SystemCoreClock','_SEGGER_RTT','object.field','data[12]']:
            self.assertEqual(d.safe_symbol(symbol), symbol)
        for bad in ['foo()','x=1','*(int*)0','x;reset','a\nquit']:
            with self.assertRaises(ValueError): d.safe_symbol(bad)
    def test_memory_limits(self):
        self.assertEqual(d.validate_memory(0x20000000, 16, False), (0x20000000,16))
        for addr,count,peripheral in [(0,0,False),(0,100000,False),(-1,4,False),(0xffffffff,4,False),(0x40000000,4,False)]:
            with self.assertRaises(ValueError): d.validate_memory(addr,count,peripheral)
        self.assertEqual(d.validate_memory(0x40000000,4,True),(0x40000000,4))
    def test_elf_identity_rejects_random_file(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'a.elf';p.write_bytes(b'not elf')
            with self.assertRaises(ValueError):d.elf_identity(p)
    def test_probe_lock_excludes_second_owner(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'probe.lock'
            with d.ProbeLock(p):
                with self.assertRaises(RuntimeError):
                    with d.ProbeLock(p): pass
            self.assertFalse(p.exists())
    def test_restore_running_and_halted(self):
        class Fake:
            def __init__(self,state):self.calls=[];self.current=state
            def state(self):return self.current
            def halt(self,note='halt'):self.calls.append('halt');self.current='halted'
            def resume(self):self.calls.append('resume');self.current='running'
        f=Fake('halted'); d.restore_target(f,'running');self.assertIn('resume',f.calls)
        f=Fake('running'); d.restore_target(f,'halted');self.assertIn('halt',f.calls)
    def test_unknown_state_not_resumed(self):
        class Fake:
            def halt(self,note='halt'):raise AssertionError('must not act')
            def resume(self):raise AssertionError('must not act')
        with self.assertRaises(RuntimeError):d.restore_target(Fake(),'unknown')

class JLinkBackendTests(unittest.TestCase):
    """The SEGGER probe path: no OpenOCD, one MI client, and a running core must not hang it."""
    def profile(self,**extra):
        # A path that is guaranteed NOT to exist on this machine, so a test can never pass by
        # borrowing whatever J-Link happens to be installed here: the argv has to come out of
        # the profile (or an explicitly injected _tools entry), never out of environment probing.
        p={'_elf':Path('firmware.elf'),'project':'.','probe':'jlink','gdb':'gdb',
           'jlink_gdb_server':'C:/nonexistent/JLinkGDBServerCL.exe','jlink_device':'STM32H723VG',
           'jlink_serial':'602712375','jlink_speed_khz':24000,'jlink_gdb_port':2331}
        p.update(extra)
        return p
    def test_server_argv_is_headless_and_portable(self):
        server=d.JLinkGDBServer(self.profile(),Path('.'))
        with self.assertRaisesRegex(RuntimeError,'jlink_gdb_server'):
            server.argv()
        tmp=Path(tempfile.mkdtemp())
        fake=str(tmp/'JLinkGDBServerCL.exe');(tmp/'JLinkGDBServerCL.exe').write_bytes(b'')
        server.profile['jlink_gdb_server']=fake
        argv=server.argv()
        self.assertEqual(argv[0],fake)
        for flag in ['-silent','-nogui','-localhostonly']:
            self.assertIn(flag,argv,'without %s the server may open a GUI or serve the network' % flag)
        self.assertEqual(argv[argv.index('-port')+1],'2331')
        self.assertEqual(argv[argv.index('-speed')+1],'24000')
        self.assertEqual(argv[argv.index('-select')+1],'USB=602712375')
        self.assertEqual(server.gdb_port,2331,'a session reads gdb_port from either backend')
    def test_server_requires_a_device_name(self):
        with self.assertRaisesRegex(ValueError,'No J-Link device name'):
            d.JLinkGDBServer(self.profile(jlink_device=None),Path('.'))
    def test_speed_and_port_overrides_win(self):
        server=d.JLinkGDBServer(self.profile(),Path('.'),speed_khz=4000,port=2400)
        self.assertEqual(server.speed_khz,4000);self.assertEqual(server.port,2400)
    def test_server_delegates_evaluate_to_the_attached_gdb_client(self):
        # check_target() works against either backend, so the J-Link backend has to answer
        # evaluate() -- without this, `flash --probe jlink` died with
        # "AttributeError: 'JLinkGDBServer' object has no attribute 'evaluate'".
        server=d.JLinkGDBServer(self.profile(),Path('.'))
        with self.assertRaisesRegex(RuntimeError,'No GDB client'):
            server.evaluate('$pc')
        class Gdb:
            def __init__(self):self.expressions=[]
            def evaluate(self,expression):self.expressions.append(expression);return '0x10010483'
        server.gdb=Gdb()
        self.assertEqual(server.evaluate('*(unsigned int *)0x5c001000'),'0x10010483')
        self.assertEqual(server.gdb.expressions,['*(unsigned int *)0x5c001000'])
    def test_jlink_state_reports_a_running_core_instead_of_hanging(self):
        # Regression: state() used to read $pc and block for the whole timeout once the target
        # ran, which is what made `identify --resume-if-halted` fail on the real board.
        class Gdb:
            def __init__(self,error):self.error=error;self.calls=[]
            def evaluate(self,x):
                self.calls.append(x)
                if self.error:raise RuntimeError(self.error)
                return '0x802e9ac <prvCheckTasksWaitingTermination>'
        session=d.ProbeSession.__new__(d.ProbeSession)
        session.backend=object();session.driver='jlink'
        session.gdb=Gdb('GDB: Selected thread is running.')
        self.assertEqual(session.state(),'running')
        session.gdb=Gdb(None)
        self.assertEqual(session.state(),'halted')
        session.gdb=Gdb('GDB: Cannot access memory')
        self.assertEqual(session.state(),'unknown')
    def test_jlink_memory_reads_dereference_a_typed_pointer(self):
        # A bare numeric expression evaluates the literal, so `(unsigned int)0xE000ED00` returned
        # the ADDRESS as if it were the value. It must be dereferenced.
        class Gdb:
            def __init__(self):self.expressions=[]
            def evaluate(self,x):self.expressions.append(x);return '0x30003'
        session=d.ProbeSession.__new__(d.ProbeSession)
        session.backend=object();session.driver='jlink';session.gdb=Gdb()
        self.assertEqual(session.read_u32(0xe000edf0),0x30003)
        self.assertEqual(session.gdb.expressions,['*(unsigned int *)0xe000edf0'])
    def test_gdb_starts_in_async_mode(self):
        # mi-async must be set as a STARTUP option: GDB refuses it later with "Cannot change this
        # setting while the inferior is running", and without it every command times out on a
        # running target while `-exec-interrupt` is never sent at all.
        source=(Path(__file__).resolve().parents[1]/'scripts'/'piny_debug.py').read_text(encoding='utf-8')
        self.assertIn("'-ex','set mi-async on'",source)
    def test_console_stream_records_are_collected(self):
        import io,queue
        g=d.GDB.__new__(d.GDB);g.token=0;g.q=queue.Queue()
        g.q.put(r'~"Section .text, range 0x80002d0 -- 0x8033cb0: matched.\n"')
        g.q.put('1^done')
        class Proc:stdin=io.StringIO()
        g.proc=Proc()
        streams=[]
        self.assertEqual(g.command('-interpreter-exec console "compare-sections"',streams=streams),{})
        self.assertEqual(streams,['Section .text, range 0x80002d0 -- 0x8033cb0: matched.\n'])
    def test_flash_refuses_an_unknown_probe_driver(self):
        with self.assertRaisesRegex(ValueError,'Unknown probe driver'):
            d.flash(self.profile(),Path('.'),driver='stlink')
    def test_cross_probe_options_are_rejected(self):
        parser=d.build_parser()
        args=parser.parse_args(['identify','--probe','jlink','--adapter-khz','500'])
        self.assertEqual(args.probe,'jlink')
        self.assertEqual(args.adapter_khz,500)
        args=parser.parse_args(['identify','--probe','openocd','--speed','24000'])
        self.assertEqual(args.speed_khz,24000)


class FlashOverJLinkTests(unittest.TestCase):
    """`flash` must work under the SEGGER probe too -- without it there is no optimization loop.

    OpenOCD cannot drive this probe (LIBUSB_ERROR_NOT_FOUND), so the J-Link path programs
    through GDB's `-target-download`, which writes Flash and verifies each block it wrote.
    """
    def profile(self):
        return {'_elf':Path('firmware.elf'),'project':'.','probe':'jlink','gdb':'gdb',
                'expected_device_id':'0x483','idcode_address':'0x5c001000'}
    def fake_session(self,mismatch_before=False,mismatch_after=False,download_error=False):
        """A session whose compare-sections answers differ for the before/after call."""
        class Backend:
            """Stands in for the J-Link backend: check_target only needs evaluate()."""
            def __init__(self):self.reads=[]
            def evaluate(self,expression):
                self.reads.append(expression)
                return '0x10010483'
        class Gdb:
            def __init__(self):
                self.calls=[];self.comparisons=0;self.running=False
            def command(self,cmd,timeout=None,streams=None):
                self.calls.append(cmd)
                if 'compare-sections' in cmd:
                    self.comparisons+=1
                    bad=mismatch_before if self.comparisons==1 else mismatch_after
                    if streams is not None:
                        streams.append('Section .text, range 0x80002d0 -- 0x8033cb0: MIS-MATCHED!\n' if bad else
                                       'Section .text, range 0x80002d0 -- 0x8033cb0: matched.\n')
                    return {}
                if '-file-exec-and-symbols' in cmd:return {'status':'done'}
                if cmd=='-target-download':
                    return {'status':'error','msg':'Load failed'} if download_error else {'status':'done'}
                return {}
            def evaluate(self,x):
                if x.strip()=='$pc':return '0x802e9ac' if not self.running else '(running)'
                return '0x1010001' if self.running else '0x30003'   # DHCSR, C_HALT while stopped
        session=d.ProbeSession.__new__(d.ProbeSession)
        session.backend=Backend();session.driver='jlink';session.gdb=Gdb()
        session.gdb.running=False
        session.actions=[]
        session.halt=lambda note='halt':session.actions.append('halt') or note
        session.resume=lambda:session.actions.append('resume')
        # The state a J-Link session is judged by is the hardware's (DHCSR), exactly as
        # ProbeSession.state() reads it; the fake must answer the same question, not a constant.
        session.state=lambda:('running' if session.gdb.running else 'halted')
        def resume_confirmed():
            session.actions.append('resume')
            session.actions.append('confirm')
            if not session.stays_halted:
                session.gdb.running=True   # `monitor go` accepted and the core really starts
            return session.state()
        session.stays_halted=True   # the hardware keeps the core stopped unless a test says otherwise
        session.resume_confirmed=resume_confirmed
        return session
    def install(self,session):
        patches=[patch.object(d,'make_session',return_value=contextlib.nullcontext(session)),
                 patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),
                 patch.object(d,'elf_identity',return_value={'path':'firmware.elf','sha256':'x','bytes':1})]
        for item in patches:
            item.start();self.addCleanup(item.stop)
    def run_flash(self,session):
        self.install(session)
        return d.flash(self.profile(),Path('.'),'jlink')
    def test_flash_downloads_and_verifies_over_jlink(self):
        session=self.fake_session();session.stays_halted=False   # the reset stopped it; resume works
        result=self.run_flash(session)
        self.assertTrue(result['flash_verified'])
        self.assertEqual(result['final_state'],'running')
        # The write must be a real MI -target-download, issued for this ELF.
        self.assertIn('-file-exec-and-symbols "firmware.elf"',session.gdb.calls)
        download=session.gdb.calls.index('-file-exec-and-symbols "firmware.elf"')+1
        self.assertEqual(session.gdb.calls[download],'-target-download')
        self.assertIn('-interpreter-exec console "monitor reset 0"',session.gdb.calls)
        self.assertEqual(session.actions,['halt','resume','confirm'],
                         'the core is halted to write, resumed after, and the resume is confirmed')
        # Two comparisons: one before the write (informational), one after (the gate).
        self.assertEqual(session.gdb.comparisons,2)
        self.assertTrue(result['elf_vs_flash_after']['reported_match'])
    def test_a_mismatch_before_flashing_is_reported_but_does_not_block(self):
        # A target that does NOT match the ELF is the normal reason to flash; only the
        # comparison AFTER the write may stop the operation.
        session=self.fake_session(mismatch_before=True);session.stays_halted=False
        result=self.run_flash(session)
        self.assertEqual(result['elf_vs_flash_before']['mismatched'],['Section .text, range 0x80002d0 -- 0x8033cb0: MIS-MATCHED!'])
        self.assertTrue(result['flash_verified'])
    def test_a_failed_download_is_reported(self):
        session=self.fake_session(download_error=True)
        with self.assertRaisesRegex(RuntimeError,'Flashing failed'):
            self.run_flash(session)
    def test_a_mismatch_after_flashing_fails_closed(self):
        session=self.fake_session(mismatch_after=True)
        with self.assertRaisesRegex(RuntimeError,'does not match the ELF afterwards'):
            self.run_flash(session)
    def test_a_target_that_does_not_run_after_flashing_fails(self):
        session=self.fake_session()   # the fake's resume_confirmed reports a core that stays halted
        with self.assertRaisesRegex(RuntimeError,'could not be confirmed as running'):
            self.run_flash(session)
    def test_a_wrong_device_family_never_reaches_the_download(self):
        session=self.fake_session()
        session.backend.evaluate=lambda expression:'0x10010412'   # STM32H72x/73x, not this part
        with self.assertRaisesRegex(RuntimeError,'refusing flash'):
            self.run_flash(session)
        self.assertNotIn('-target-download',session.gdb.calls)


class ResumeOverJLinkTests(unittest.TestCase):
    """Resuming must go through the J-Link's own run control and be confirmed by the hardware.

    MEASURED ON THIS BOARD: GDB's `-exec-continue` left DHCSR C_HALT set (0x30003 before and
    after), so GDB reported a run that never happened, and while it believed that it refused
    every memory read with "Cannot execute this command while the target is running". A resume
    that is only checked against GDB's own bookkeeping therefore cannot be trusted, which is
    exactly how a flash would have left the board standing still while reporting success.
    """
    class FakeGdb:
        """Answers like GDB does: ``$pc`` is a number or the literal ``(running)``, memory is data."""
        def __init__(self,pc='0x802e9ac',dhcsr='0x1010001'):
            self.calls=[];self.pc=pc;self.dhcsr=dhcsr;self.running=False
        def command(self,cmd,timeout=None,streams=None):
            self.calls.append(cmd)
            if '-interpreter-exec console "monitor go"'==cmd:self.resume()
            return {}
        def resume(self):self.running=True   # the core really starts; DHCSR says so
        def evaluate(self,expression):
            if expression.strip()=='$pc':return '(running)' if self.running else self.pc
            return self.dhcsr if self.running else '0x30003'   # C_HALT stays set until a real resume
    class FakeBackend:
        """Stands in for JLinkGDBServer: ``go`` must transmit ``monitor go`` for real."""
        def __init__(self,gdb):self.gdb=gdb;self.gos=[]
        def go(self):
            self.gos.append(True)
            return self.gdb.command('-interpreter-exec console "monitor go"',timeout=60)
    def session(self,pc='0x802e9ac',dhcsr='0x1010001'):
        # ``driver`` is what selects the J-Link-native run control, so the fake must carry it
        # exactly as ``make_session`` sets it; without it resume() falls back to -exec-continue.
        s=d.ProbeSession.__new__(d.ProbeSession)
        s.gdb=self.FakeGdb(pc,dhcsr);s.backend=self.FakeBackend(s.gdb);s.driver='jlink'
        return s
    def test_resume_uses_the_jlink_go_command_not_exec_continue(self):
        s=self.session()                     # a halted core: $pc is a number, not "(running)"
        self.assertEqual(s.resume_confirmed(),'running')
        self.assertEqual(s.backend.gos,[True],'the resume goes through J-Link run control')
        self.assertEqual(s.gdb.calls,['-interpreter-exec console "monitor go"'],
                         'monitor go is the resume, and DHCSR is what confirms it')
        self.assertNotIn('-exec-continue',s.gdb.calls)
    def test_the_server_go_is_the_one_that_sends_monitor_go(self):
        # ProbeSession.resume() delegates to the server, so the server method is what must
        # actually transmit `monitor go`; otherwise the resume would be a silent no-op.
        server=d.JLinkGDBServer.__new__(d.JLinkGDBServer)
        server.gdb=self.FakeGdb()
        server.go()
        self.assertEqual(server.gdb.calls,['-interpreter-exec console "monitor go"'])
    def test_resume_is_not_accepted_while_the_hardware_still_halts_the_core(self):
        # GDB claims the core runs, but C_HALT is still set: this is the exact signature of the
        # `-exec-continue` false success, and it must not be reported as a resume.
        s=self.session()
        s.gdb.resume=lambda:None            # `monitor go` is accepted but the core stays stopped
        with patch.object(d,'time',type('T',(),{'sleep':staticmethod(lambda x:None)})):
            with self.assertRaisesRegex(RuntimeError,'could not be confirmed'):
                d._resume_and_confirm(s,attempts=1)
    def test_halt_confirmed_reports_unknown_when_the_core_cannot_be_read(self):
        s=self.session()
        def refuse(expression):raise RuntimeError('Cannot execute this command while the target is running')
        s.gdb.evaluate=refuse
        self.assertIsNone(s.halt_confirmed())
    def test_an_advancing_rtos_tick_rescues_a_resume_dhcsr_cannot_confirm(self):
        # MEASURED ON THIS BOARD: DHCSR reported a frozen 0x30003 (C_HALT set, i.e. "halted")
        # for a core that was demonstrably executing at ~988 ticks/s. The RTOS tick is written
        # by the firmware, so when it moves the CPU IS running and a bad DHCSR read must not
        # overrule it -- otherwise a healthy board gets reported as standing still.
        s=self.session()
        s.gdb.resume=lambda:None            # DHCSR keeps claiming halted
        ticks=iter([498085,498371])         # the firmware ticked 286 times in the window
        s.tick_count=lambda symbol=None:next(ticks)
        with patch.object(d,'time',type('T',(),{'sleep':staticmethod(lambda x:None)})):
            self.assertEqual(d._resume_and_confirm(s,attempts=1),'running')
    def test_a_stalled_rtos_tick_still_refuses_the_resume(self):
        # The tick rescue must not become a blanket pass: a frozen tick plus a halted DHCSR is
        # a genuinely stopped board and has to stay an error.
        s=self.session()
        s.gdb.resume=lambda:None
        s.tick_count=lambda symbol=None:498085          # never moves
        with patch.object(d,'time',type('T',(),{'sleep':staticmethod(lambda x:None)})):
            with self.assertRaisesRegex(RuntimeError,'could not be confirmed'):
                d._resume_and_confirm(s,attempts=1)
    def test_the_liveness_probe_reports_ticks_not_a_debug_register(self):
        s=self.session()
        s.profile={'freertos_tick_symbol':'0x20007e5c'}
        def counted(symbol=None):
            s._n=getattr(s,'_n',[])+[1]
            return 498085 if len(s._n)==1 else 498371
        s.tick_count=counted
        live=d.probe_liveness(s,seconds=0.1)
        self.assertTrue(live['checked'])
        self.assertTrue(live['running'])
        self.assertEqual(live['tick_before'],498085)
        self.assertEqual(live['tick_after'],498371)
        self.assertEqual(live['advanced'],286)
        self.assertEqual(s.backend.gos,[True],'the probe has to start the core to watch it run')
    def test_the_ticks_are_sampled_only_after_the_core_is_started(self):
        # MEASURED ON THIS BOARD: the first memory read after attach is answered from a debug
        # cache primed at connect, so a session that read the tick twice 4 s apart got the SAME
        # value (213916 / 213916) for a board that was clearly executing. A window opened by
        # that stale sample compares two copies of one number and proves nothing, so the resume
        # must come FIRST -- which is the whole reason the probe starts the core at all.
        s=self.session()
        s.profile={'freertos_tick_symbol':'0x20007e5c'}
        order=[]
        s.resume=lambda:order.append('resume')
        s.tick_count=lambda symbol=None:(order.append('read'),498085 if order.count('read')==1 else 498371)[1]
        d.probe_liveness(s,seconds=0.1)
        self.assertEqual(order,['resume','read','read'],
                         'the first tick sample must be taken after the resume that drops the cache')
    def test_the_liveness_probe_declines_when_the_profile_has_no_tick_symbol(self):
        # Not every image is FreeRTOS: without a known counter the probe must say so rather
        # than report a healthy-looking "running" it never verified.
        s=self.session()
        s.profile={}
        live=d.probe_liveness(s)
        self.assertFalse(live['checked'])
        self.assertIn('freertos_tick_symbol',live['reason'])


if __name__ == '__main__':unittest.main()


class ReliabilityTests(unittest.TestCase):
    def test_restore_already_running_is_noop(self):
        class Fake:
            def state(self):return 'running'
            def halt(self,note='halt'):raise RuntimeError('target not halted')
            def resume(self):raise AssertionError('must not resume an already running target')
        d.restore_target(Fake(),'running')
    def test_restore_does_not_resume_unknown_state(self):
        class Fake:
            def state(self):return 'unknown'
            def halt(self,note='halt'):raise AssertionError('must not act')
            def resume(self):raise AssertionError('must not act')
        with self.assertRaises(RuntimeError):d.restore_target(Fake(),'running')
    def test_mi_c_octal_string(self):
        self.assertEqual(d.parse_mi(r'1^done,value="A\011B"')[1]['value'],'A\tB')
    def test_mi_error_not_success(self):
        import io,queue
        g=d.GDB.__new__(d.GDB);g.token=0;g.q=queue.Queue();g.q.put('1^error,msg="cannot access memory"')
        class Proc:stdin=io.StringIO()
        g.proc=Proc()
        with self.assertRaisesRegex(RuntimeError,'cannot access memory'):g.command('-bad')
    def test_mi_timeout(self):
        import io,queue
        g=d.GDB.__new__(d.GDB);g.token=0;g.q=queue.Queue()
        class Proc:stdin=io.StringIO()
        g.proc=Proc()
        with self.assertRaises(TimeoutError):g.command('-no-response',timeout=.001)
    def test_tcl_catch_error_not_success(self):
        class Sock:
            def settimeout(self,t):pass
            def sendall(self,b):pass
            def recv(self,n):return b'1\nverification failed\x1a'
        with tempfile.TemporaryDirectory() as t:
            o=d.OpenOCD.__new__(d.OpenOCD);o.sock=Sock();o.out=Path(t)
            with self.assertRaisesRegex(RuntimeError,'verification failed'):o.command('verify_image firmware.elf')

class SnapshotFlowTests(unittest.TestCase):
    """`registers` must verify the ELF against Flash before it resolves symbols, and must always
    put the core back the way it found it. The backend identity checks inside ProbeSession use
    ``isinstance``, so the fakes here are real OpenOCD / JLinkGDBServer objects with the process
    side neutralised."""
    def setup_fakes(self,fail_verify=False,fail_compare=False):
        class FakeOpenOCD(d.OpenOCD):
            def __init__(self):self.out=Path('.');self.adapter_khz=500;self.current='running';self.calls=[];self.gdb_port=1234
            def __enter__(self):self.state_at_connect=self.current;return self
            def __exit__(self,*args):pass
            def state(self):return self.current
            def command(self,c,**kw):
                self.calls.append(c)
                if c=='halt':self.current='halted'
                if c=='resume':self.current='running'
                if c.startswith('verify_image') and fail_verify:raise RuntimeError('firmware mismatch')
                return ''
        class FakeServer(d.JLinkGDBServer):
            def __init__(self):self.device='STM32H723VG';self.speed_khz=24000;self.port=2331;self.gdb_port=2331
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Gdb:
            def __init__(self):self.calls=[]
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def evaluate(self,x):return '544000000'
            def command(self,c,timeout=20,streams=None):
                self.calls.append(c)
                if c=='-exec-interrupt':return {}
                if c=='-data-list-register-names':return {'register-names':['r0','pc']}
                if c=='-data-list-register-values x':return {'register-values':[{'number':'0','value':'0x1'},{'number':'1','value':'0x08000000'}]}
                if c.startswith('-interpreter-exec console'):
                    # The console text arrives as MI stream records, never in the result record:
                    # this is what `-interpreter-exec console "compare-sections"` really replies.
                    text='Section .text, range 0x80002d0 -- 0x8033cb0: matched.\n'
                    if fail_compare:text='Section .text, range 0x80002d0 -- 0x8033cb0: MIS-MATCHED!\n'
                    if streams is not None:streams.append(text)
                    return {}
                return {'memory':[{'contents':'00'*24}]}
        return FakeOpenOCD(),FakeServer(),Gdb()
    def run_snapshot(self,symbols=(),fail_verify=False,driver='openocd',fail_compare=False):
        assert driver in ('openocd','jlink'),'call run_snapshot with keywords: driver, not a bare value'
        o,server,g=self.setup_fakes(fail_verify,fail_compare)
        session=d.ProbeSession.__new__(d.ProbeSession)
        session.profile={};session.out=Path('.');session.driver=driver;session.gdb=g
        session.backend=o if driver=='openocd' else server
        session.opened=session.backend;session.halt_issued=False;session.adapter_khz=500
        # The fake is handed over wrapped in nullcontext: a real ProbeSession.__enter__ would
        # spawn the probe process and GDB, and an instance-level __enter__ would be ignored
        # because Python looks special methods up on the type.
        with patch.object(d,'elf_identity',return_value={'sha256':'test'}),patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),patch.object(d,'make_session',return_value=contextlib.nullcontext(session)):
            profile={'_elf':Path('firmware.elf'),'probe':driver}
            try:r=d.snapshot(profile,Path('.'),symbols)
            except Exception as exc:return o,g,exc
            return o,g,r
    def test_raw_registers_do_not_require_flash_read(self):
        o,g,r=self.run_snapshot()
        self.assertIsInstance(r,dict)
        self.assertFalse(any(c.startswith('verify_image') for c in o.calls))
        self.assertEqual(r['final_state'],'running')
    def test_symbol_read_requires_match(self):
        o,g,r=self.run_snapshot(['SystemCoreClock'])
        self.assertTrue(r['elf_verified']);self.assertEqual(r['symbols']['SystemCoreClock'],'544000000')
    def test_verify_failure_restores_state(self):
        # Symbols are what trigger the ELF verification, and the OpenOCD driver is passed
        # explicitly: snapshot's driver argument must never be left to a positional default.
        o,g,r=self.run_snapshot(['SystemCoreClock'],driver='openocd',fail_verify=True)
        self.assertIsInstance(r,RuntimeError);self.assertEqual(o.current,'running')
    def test_jlink_verifies_with_read_only_console_compare(self):
        # `-data-compare-sections` is not a GDB command ("Undefined MI command"), so the J-Link
        # path must use `-interpreter-exec console "compare-sections"` and read its stream output.
        o,g,r=self.run_snapshot(['SystemCoreClock'],driver='jlink')
        self.assertIsInstance(r,dict)
        self.assertTrue(r['elf_verified'])
        self.assertEqual(r['section_comparison']['command'],'compare-sections')
        self.assertIn('matched',r['section_comparison']['output'])
        self.assertFalse(any(c.startswith('-data-compare-sections') for c in g.calls))
        self.assertFalse(any(c.startswith('-target-download') for c in g.calls),
                         'the J-Link path must never write Flash to verify')
    def test_jlink_mismatch_refuses_symbols_and_restores(self):
        o,g,r=self.run_snapshot(['SystemCoreClock'],driver='jlink',fail_compare=True)
        self.assertIsInstance(r,RuntimeError)
        self.assertIn('does not match the image in Flash',str(r))
        self.assertEqual(o.current,'running')
    def test_jlink_unreadable_comparison_is_not_treated_as_verified(self):
        import contextlib
        # An empty console stream (no "matched" line) must fail closed, never count as verified.
        o,server,g=self.setup_fakes()
        g.command=lambda c,timeout=20,streams=None:{}
        session=d.ProbeSession.__new__(d.ProbeSession)
        session.profile={};session.out=Path('.');session.driver='jlink';session.gdb=g
        session.backend=server;session.opened=server;session.halt_issued=False;session.adapter_khz=500
        with patch.object(d,'elf_identity',return_value={'sha256':'test'}),patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),patch.object(d,'make_session',return_value=contextlib.nullcontext(session)):
            with self.assertRaisesRegex(RuntimeError,'no readable result'):
                d.snapshot({'_elf':Path('firmware.elf'),'probe':'jlink'},Path('.'),['SystemCoreClock'])
        self.assertEqual(o.current,'running')

class IdentifyTests(unittest.TestCase):
    """The read-only SWD check must never halt, reset or flash the target."""
    def fake(self,state='running',device=0x10010483,cpuid=0x411fc272,dhcsr=0x03000011,
             halt_on_connect=False,f4_device=0x10010413,clock=550000000):
        """A stand-in for OpenOCD. ``read_memory`` answers the raw 32-bit registers identify reads.

        The device id and the CPUID must differ, because identify reads them from two different
        addresses and compares each against its own expected value.
        ``f4_device`` answers the STM32F4 idcode address, because identify takes that address from
        the profile's chip rather than from a constant: the whole point of the chip table is that
        a second board moves this read somewhere else."""
        class Ocd(d.OpenOCD):
            adapter_khz=500
            gdb_port=1234
            def __init__(self):
                # `state_at_connect` is what OpenOCD observes inside `init`, i.e. the state the
                # core really had before this debug session touched it; `current` is the state the
                # session reports afterwards, which for halt_on_connect is 'halted'.
                self.state_at_connect=state
                self.current='halted' if halt_on_connect else state
                self.calls=[];self.out=Path('.')
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def state(self):return self.current
            def command_resume(self):self.calls.append('resume');self.current='running'
            def command(self,c,**kw):
                self.calls.append(c)
                if c=='resume':self.current='running'
                if c=='halt':self.current='halted'
                if c.startswith('read_memory'):
                    if '0x5c001000' in c:return hex(device)
                    if '0xe0042000' in c:return hex(f4_device)
                    if '0xe000ed00' in c:return hex(cpuid)
                    if '0xe000edf0' in c:return hex(dhcsr)
                    if '0xe000edfc' in c:return '0x1000000'
                    if '0x20000004' in c:return hex(clock)
                    return '0x0'
                return ''
        return Ocd()
    def session(self,backend,driver='openocd'):
        """A context manager standing in for make_session's ProbeSession.

        A real ProbeSession cannot be built here (its __enter__ spawns the probe process and GDB),
        and an instance-level ``__enter__`` would be ignored because Python looks special methods
        up on the type -- `with lock, make_session(...) as s` would then rebind `s` to whatever
        the real __enter__ returned. ``nullcontext`` enters to the object itself, which is exactly
        what the with-body needs, and ``isinstance`` checks inside the code under test still pass
        because this is a genuine ProbeSession built with __new__."""
        s=d.ProbeSession.__new__(d.ProbeSession)
        s.profile={};s.out=Path('.');s.driver=driver;s.opened=backend;s.backend=backend
        s.gdb=None;s.halt_issued=False;s.adapter_khz=getattr(backend,'adapter_khz',None)
        # identify() drives the target through the session interface, so the fake must offer it:
        # these calls are the observable evidence that identify did (or did not) touch the core.
        s.resume=backend.command_resume
        s.halt=lambda note='halt':(backend.command('halt'),setattr(s,'halt_issued',True))[0]
        return contextlib.nullcontext(s)
    #: fake() builds the target; everything else is an identify() keyword argument.
    TARGET_KEYS=('state','device','cpuid','dhcsr','halt_on_connect','f4_device','clock')
    def run_identify(self,profile_extra=None,profile=None,**kw):
        target={k:kw.pop(k) for k in list(kw) if k in self.TARGET_KEYS}
        o=self.fake(**target)
        # The base profile states the H723 facts explicitly, which is the older way to describe a
        # rig and must keep working. `profile=` replaces it wholesale for the cases that exercise
        # the newer way: naming the chip and letting the table supply everything else.
        profile=dict(profile) if profile is not None else {
                 '_elf':Path('firmware.elf'),'idcode_address':'0x5c001000','expected_device_id':'0x483',
                 'adapter_khz':500}
        profile.update(profile_extra or {})
        session=self.session(o)
        with patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),patch.object(d,'make_session',return_value=session):
            return o,d.identify(profile,Path('.'),None,**kw)
    def test_running_target_is_never_halted(self):
        o,r=self.run_identify()
        self.assertEqual(o.calls,[c for c in o.calls if c.startswith('read_memory')])
        self.assertFalse(r['halt_issued']);self.assertFalse(r['reset_issued'])
        self.assertTrue(r['matches_expected_device'])
        self.assertEqual(r['state_at_exit'],'running')
        self.assertEqual(r['dhcsr']['c_halt'],False)
        self.assertTrue(r['dhcsr']['c_debugen'])
    def test_unexpected_device_id_is_reported_not_hidden(self):
        o,r=self.run_identify(device=0x10010450)
        self.assertFalse(r['matches_expected_device'])
        # The note has to name both numbers: "the device id is wrong" without the value that
        # answered is not something anybody can act on.
        note=[n for n in r['notes'] if 'device id is' in n]
        self.assertTrue(note,'an unexpected device id must be reported in the notes')
        self.assertIn('0x450',note[0]);self.assertIn('0x483',note[0])
    def test_a_second_chip_is_one_profile_key(self):
        """A profile that only names the F407 gets the whole identity check.

        This is what the chip table exists for. The device id, the idcode address and the core
        were module constants describing one H723, so the second board on the same bench was
        rejected by the first board's check -- and the only way to add it was to edit code.
        """
        o,r=self.run_identify(profile={'_elf':Path('firmware.elf'),'chip':'stm32f407ighx',
                                       'adapter_khz':500},
                              device=0x10010413,cpuid=0x410fc241)
        self.assertEqual(r['chip'],'stm32f407ighx');self.assertTrue(r['chip_known'])
        self.assertEqual(r['core'],'Cortex-M4');self.assertEqual(r['core_expected'],'Cortex-M4')
        self.assertEqual(r['expected_device_id'],'0x413')
        self.assertEqual(r['expected_cpuid'],'0x410fc241')
        self.assertTrue(r['matches_expected_device'])
        self.assertFalse([n for n in r['notes'] if 'device id is' in n],r['notes'])
        # The identity came from the F4's own register, not from the H7 address the profile used
        # to have to carry.
        self.assertTrue(any('0xe0042000' in c for c in o.calls),o.calls)
        self.assertFalse(any('0x5c001000' in c for c in o.calls),o.calls)
    def test_an_unknown_chip_is_reported_and_the_profile_is_still_used(self):
        """Silicon the table has never seen must degrade to the profile, not to an error.

        A part added by hand is a legitimate rig; what is not legitimate is silently expecting
        the default chip's CPUID, which would report a mismatch for a board that is behaving.
        """
        o,r=self.run_identify(profile_extra={'chip':'stm32f103c8tx'})
        self.assertFalse(r['chip_known'])
        self.assertEqual(r['expected_device_id'],'0x483')
        self.assertIsNone(r['expected_cpuid'])
        self.assertTrue(r['matches_expected_device'])
        self.assertTrue(any('not one this package knows' in n for n in r['notes']),r['notes'])
    def test_the_clock_systemview_divides_by_is_checked_against_the_target(self):
        """A wrong cycle_frequency_hz rescales every CPU load, so identify reads the real one.

        The number is not a fact about the profile, it is a fact about the board, and it is the
        divisor SystemView uses: 550 MHz declared against a 168 MHz target reports a busy
        percentage 3.3x too small while looking perfectly plausible in the CSV.
        """
        with patch.object(d,'symbol_from_elf',return_value='0x20000004'):
            o,r=self.run_identify(profile_extra={'cycle_frequency_hz':550000000})
            self.assertEqual(r['system_core_clock']['value_hz'],550000000)
            self.assertTrue(r['system_core_clock']['matches_profile'])
            self.assertFalse([n for n in r['notes'] if 'SystemCoreClock' in n],r['notes'])
            o,r=self.run_identify(profile_extra={'cycle_frequency_hz':168000000},clock=550000000)
        self.assertEqual(r['system_core_clock']['profile_hz'],168000000)
        self.assertFalse(r['system_core_clock']['matches_profile'])
        note=[n for n in r['notes'] if 'SystemCoreClock' in n]
        self.assertTrue(note,'a clock that disagrees with the target must be reported')
        self.assertIn('550000000',note[0]);self.assertIn('168000000',note[0])
        self.assertIn('SystemView',note[0])
    def test_core_halted_by_connection_is_resumed_and_reported(self):
        o,r=self.run_identify(halt_on_connect=True)
        self.assertIn('resume',o.calls)
        self.assertEqual(r['state_at_exit'],'running')
        self.assertEqual(r['state_before_probe'],'running')
        self.assertTrue(any('resumed' in n for n in r['notes']))
    def test_core_halted_by_connection_can_be_left_halted(self):
        o,r=self.run_identify(halt_on_connect=True,resume_if_halted=False)
        self.assertNotIn('resume',o.calls)
        self.assertEqual(r['state_at_exit'],'halted')
    def test_core_already_halted_is_not_resumed_silently(self):
        # A stop that this command did not cause must not be undone on its own.
        o,r=self.run_identify(state='halted')
        self.assertNotIn('resume',o.calls)
        self.assertEqual(r['state_at_exit'],'halted')
        self.assertTrue(any('already halted' in n for n in r['notes']))
    def test_core_already_halted_is_resumed_only_on_request(self):
        o,r=self.run_identify(state='halted',resume_if_halted=True)
        self.assertIn('resume',o.calls)
        self.assertEqual(r['state_at_exit'],'running')
    def test_a_profile_that_states_no_expectation_gets_no_verdict(self):
        """Silence is reported as silence: a missing expectation is not a failed one.

        ``matches_expected_device`` is what the flash gate reads, so folding "the profile says
        nothing" into False would either refuse a legitimate flash or, worse, let a reader believe
        the reported id had been compared against something. It also must not invent the id of the
        part this package happens to know best -- that is the defect the chip table removed.
        """
        o,r=self.run_identify(profile={'_elf':Path('firmware.elf'),'idcode_address':'0x5c001000'})
        self.assertEqual(r['device_id'],'0x483')
        self.assertIsNone(r['matches_expected_device'])
        self.assertIsNone(r['expected_device_id'])
        self.assertTrue([n for n in r['notes'] if 'without a verdict' in n],r['notes'])
        self.assertFalse([n for n in r['notes'] if 'refuses to flash' in n],r['notes'])
    def test_the_reset_cause_is_not_read_from_another_part(self):
        """--read-reset-cause with nothing to read refuses instead of clearing a foreign register.

        The read is destructive -- it clears the flags it reports -- so guessing an address would
        both destroy the board's reset history and then report another family's bit names as this
        board's cause. The chip table makes that address a chip fact, which is why the honest
        answer here is a refusal rather than the default part's register.
        """
        o,r=self.run_identify(profile={'_elf':Path('firmware.elf'),'idcode_address':'0x5c001000'},
                              read_reset_cause=True)
        self.assertNotIn('reset_cause',r)
        self.assertTrue([n for n in r['notes'] if 'is not guessed' in n],r['notes'])
        self.assertFalse([c for c in o.calls if '0x58024cd0' in c.lower()],o.calls)
    def test_a_named_chip_supplies_the_reset_cause_register(self):
        """The same call with a chip named reads the register that part actually has."""
        o,r=self.run_identify(profile_extra={'chip':'stm32f407ighx'},read_reset_cause=True)
        self.assertEqual(r['reset_cause']['address'],'0x40023874')
        self.assertTrue(any('0x40023874' in c.lower() for c in o.calls),o.calls)
        self.assertFalse(any('0x58024cd0' in c.lower() for c in o.calls),o.calls)
        self.assertTrue(r['reset_cause']['cleared_by_this_read'])
    def test_unanswered_target_raises_before_any_halt(self):
        o=self.fake(state='unknown')
        profile={'_elf':Path('firmware.elf'),'idcode_address':'0x5c001000','expected_device_id':'0x483',
                 'adapter_khz':500}
        session=self.session(o)
        with patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),patch.object(d,'make_session',return_value=session):
            # The message deliberately does not name a transport: this path runs for both the
            # OpenOCD and the J-Link backend, and the state it reports is the honest detail.
            with self.assertRaisesRegex(RuntimeError,"did not answer over the debug port"):
                d.identify(profile,Path('.'))
        self.assertEqual(o.calls,[])
    def test_dhcsr_decoding_names_the_stop_reason(self):
        locked=d.decode_dhcsr(0x00080001)
        self.assertTrue(locked['c_debugen']);self.assertFalse(locked['c_halt'])
        self.assertTrue(locked['s_lockup']);self.assertFalse(locked['s_halt'])
    def test_identify_reports_an_inconclusive_retire_probe_without_halting(self):
        # Regression: the probe used to answer False here, i.e. it claimed the firmware was not
        # running purely because this adapter never sets S_RETIRE_ST.
        o,r=self.run_identify(dhcsr=0x00010001)
        self.assertIsNone(r['cpu_executing'])
        self.assertTrue(any('inconclusive' in n for n in r['notes']))
        self.assertFalse(r['halt_issued'])
        self.assertEqual(r['state_at_exit'],'running')

class DhcsrBitTests(unittest.TestCase):
    """Bit positions of ARMv7-M DHCSR, as CMSIS core_cm7.h states them."""
    def test_running_core_as_read_on_the_h723_board(self):
        # 0x01010001 is what a running STM32H723 answers on every read: debug enabled, S_REGRDY and
        # S_RETIRE_ST. Bit 24 was once decoded as S_RESET_ST, i.e. "the core was just reset".
        v=d.decode_dhcsr(0x01010001)
        self.assertTrue(v['s_retire_st']);self.assertFalse(v['s_reset_st'])
        self.assertTrue(v['bits']['S_RETIRE_ST']);self.assertTrue(v['bits']['S_REGRDY'])
    def test_status_bits(self):
        for bit,key in ((17,'s_halt'),(18,'s_sleep'),(19,'s_lockup'),(24,'s_retire_st'),(25,'s_reset_st')):
            v=d.decode_dhcsr(1<<bit)
            self.assertEqual([k for k,x in v.items() if x is True],[key],bit)

class CompareSectionsTests(unittest.TestCase):
    """GDB says "MIS-MATCHED!", with a hyphen: gdb/remote.c prints exactly that."""
    HEAD='Section .isr_vector, range 0x8000000 -- 0x80002cc: '
    def compare(self,text):
        session=type('S',(),{})();session.gdb=type('G',(),{})()
        session.gdb.command=lambda c,timeout=20,streams=None:streams.append(text) or {}
        return d.verify_flash_matches_elf(session,'firmware.elf')
    def test_all_sections_mismatched_is_not_a_match(self):
        # MEASURED: this output, from a board holding a different image, was reported as
        # mismatched=[] and reported_match=True, so every flash "verified" whatever was in it.
        r=self.compare(self.HEAD+'MIS-MATCHED!\nwarning: One or more sections of the target image '
                       'does not match the loaded file\n')
        self.assertEqual(r['mismatched'],[self.HEAD+'MIS-MATCHED!'])
        self.assertFalse(r['reported_match'])
    def test_one_mismatch_among_matches_is_not_a_match(self):
        r=self.compare(self.HEAD+'matched.\n'+self.HEAD.replace('.isr_vector','.text')+'MIS-MATCHED!\n')
        self.assertEqual(len(r['mismatched']),1);self.assertFalse(r['reported_match'])
    def test_all_matched(self):
        r=self.compare(self.HEAD+'matched.\n')
        self.assertEqual(r['mismatched'],[]);self.assertTrue(r['reported_match'])

class IdentifyOverJLinkTests(unittest.TestCase):
    """A J-Link attach halts the core; what identify may conclude depends on whose image is in Flash."""
    TICK=0x2000bd14;CLOCK=0x20000008
    def run_identify(self,vector_table,tick_runs=True,**kw):
        test=self
        class Gdb:
            def __init__(self):self.calls=[]
            def command(self,cmd,timeout=20,streams=None):
                self.calls.append(cmd)
                if 'compare-sections .isr_vector' in cmd and streams is not None and vector_table:
                    streams.append('Section .isr_vector, range 0x8000000 -- 0x80002cc: '+vector_table+'\n')
                return {}
        s=d.ProbeSession.__new__(d.ProbeSession)
        s.profile={'freertos_tick_symbol':None,'_elf':Path('firmware.elf')};s.out=Path('.');s.driver='jlink'
        s.gdb=Gdb();s.opened=s.backend=object();s.halt_issued=False;s.adapter_khz=None
        s.current='halted';s.reads=[];s.ticks=100
        s.state=lambda:s.current
        s.resume=lambda:setattr(s,'current','running')
        s.resume_confirmed=lambda:(s.resume(),s.current)[1]
        def tick(symbol=None):
            s.reads.append(int(symbol,0));s.ticks+=1500 if tick_runs else 0;return s.ticks
        s.tick_count=tick
        def read(address):
            s.reads.append(address)
            return {0x5c001000:0x10016483,0xe000ed00:0x411fc272,0xe000edf0:0x01010001 if s.current=='running'
                    else 0x00030003,0xe000edfc:0x01000000,test.CLOCK:550000000}[address]
        s.read_u32=read
        symbols={'xTickCount':hex(self.TICK),'SystemCoreClock':hex(self.CLOCK)}
        with patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),\
             patch.object(d,'make_session',return_value=contextlib.nullcontext(s)),\
             patch.object(d,'symbol_from_elf',side_effect=lambda p,name:symbols.get(name)),\
             patch.object(d.time,'sleep'):
            return s,d.identify({'_elf':Path('firmware.elf'),'probe':'jlink','chip':'stm32h723vgtx'},Path('.'),**kw)
    def test_the_profiles_own_image(self):
        s,r=self.run_identify('matched.')
        self.assertTrue(r['elf_matches_flash']);self.assertTrue(r['liveness']['running'])
        self.assertEqual(r['state_at_entry'],'running');self.assertTrue(r['system_core_clock']['matches_profile'])
    def test_another_image_in_flash_gives_no_verdict_from_this_elf(self):
        # MEASURED: with other firmware on the board identify read this ELF's addresses anyway and
        # reported "the core really is stopped" and a 275 MHz clock for a board running at 550 MHz.
        s,r=self.run_identify('MIS-MATCHED!')
        self.assertFalse(r['elf_matches_flash'])
        self.assertNotIn(self.TICK,s.reads);self.assertNotIn(self.CLOCK,s.reads)
        self.assertFalse(r['liveness']['checked']);self.assertNotIn('system_core_clock',r)
        self.assertFalse(any('really is stopped' in n for n in r['notes']),r['notes'])
        self.assertTrue(any('not the ELF of this profile' in n for n in r['notes']),r['notes'])
        self.assertEqual(r['state_at_exit'],'running','the attach must not leave a foreign firmware halted')
    def test_leave_halted_is_honoured_for_another_image(self):
        s,r=self.run_identify('MIS-MATCHED!',resume_if_halted=False)
        self.assertEqual(s.current,'halted')
    def test_a_frozen_tick_is_not_described_as_an_untouched_core(self):
        s,r=self.run_identify('matched.',tick_runs=False)
        self.assertFalse(r['liveness']['running'])
        self.assertFalse(any('no register was written' in n for n in r['notes']),r['notes'])
    def test_an_unanswered_comparison_keeps_the_old_behaviour(self):
        s,r=self.run_identify('')
        self.assertIsNone(r['elf_matches_flash']);self.assertTrue(r['liveness']['running'])

class RegistersOverJLinkTests(unittest.TestCase):
    """The attach halts the core, so 'halted' on entry is not evidence that the firmware was stopped."""
    def run_registers(self,resumes=True,**kw):
        class Gdb:
            def command(self,cmd,timeout=20,streams=None):
                return {'register-names':['pc'],'register-values':[{'number':'0','value':'0x1'}],'memory':[]}
        s=d.ProbeSession.__new__(d.ProbeSession)
        s.profile={};s.driver='jlink';s.gdb=Gdb();s.opened=s.backend=object();s.halt_issued=False
        s.current='halted';s.state=lambda:s.current;s.halt=lambda why:None
        s.resume_confirmed=lambda:(setattr(s,'current','running' if resumes else 'halted'),s.current)[1]
        with patch.object(d,'elf_identity',return_value={}),\
             patch.object(d,'ProbeLock',return_value=contextlib.nullcontext()),\
             patch.object(d,'make_session',return_value=contextlib.nullcontext(s)):
            return s,d.snapshot({'_elf':Path('firmware.elf'),'probe':'jlink'},Path('.'),**kw)
    def test_the_core_the_attach_halted_is_resumed(self):
        s,r=self.run_registers()
        self.assertEqual(s.current,'running');self.assertEqual(r['final_state'],'running')
        self.assertEqual(r['initial_state'],'unknown');self.assertIn('--leave-halted',r['state_note'])
    def test_leave_halted_keeps_it_stopped(self):
        s,r=self.run_registers(leave_halted=True)
        self.assertEqual((s.current,r['initial_state'],r['final_state']),('halted',)*3)
    def test_a_core_that_does_not_resume_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError,'did not resume'):self.run_registers(resumes=False)

class LicenseCheckTests(unittest.TestCase):
    def check(self,**license):
        import piny_view
        with tempfile.TemporaryDirectory() as base:
            sample=Path(base)/'sample.svdat';sample.write_bytes(b'x')
            with patch.object(d,'tool_path',return_value='SystemView'),\
                 patch.object(d,'systemview_sample',return_value=sample),\
                 patch.object(d.subprocess,'Popen'),patch.object(d,'stop_process') as stop,\
                 patch.object(piny_view,'windows',return_value=[]),\
                 patch.object(piny_view,'accept_license',return_value=dict({'answered':False,'licensed':False},**license)):
                report=d.license_check({})
            stop.assert_called_once();return report
    def test_an_answered_dialog_and_an_installed_license_both_pass(self):
        for outcome in ('answered','licensed'):
            report=self.check(**{outcome:True})
            self.assertTrue(report['ok'],outcome);self.assertNotIn('note',report)
    def test_neither_is_a_failure(self):
        report=self.check();self.assertFalse(report['ok']);self.assertIn('not answered',report['note'])

class UnnamedSystemViewTests(unittest.TestCase):
    def test_a_profile_that_names_no_systemview_uses_the_installed_one(self):
        # MEASURED on macOS: doctor said "usable", then record failed with "no systemview was found"
        # although /Applications/SEGGER/SystemView was there: discovery had skipped the unnamed key.
        import piny_tools
        with tempfile.TemporaryDirectory() as tmp:
            exe=Path(tmp)/'SystemView';exe.write_text('')
            profile=Path(tmp)/'p.json';profile.write_text(json.dumps({'project':tmp,'elf':'a.elf','probe':'jlink'}))
            def find(key,configured=None,**kw):
                return {'key':key,'path':str(exe),'source':'test','exists':key=='systemview'}
            with patch.object(piny_tools,'discover',return_value={'tools':{}}),patch.object(piny_tools,'find_tool',side_effect=find):
                self.assertEqual(d.tool_path(d.load_profile(profile),'systemview'),str(exe))
            self.assertEqual(d.load_profile(profile,discover_tools=False)['_tools'],{})

class RetireProbeTests(unittest.TestCase):
    """S_RETIRE_ST is the only no-halt execution signal, and it lies in both directions."""
    def check(self,second_raw,first=False):
        return d.interpret_retire_probe(first,d.decode_dhcsr(second_raw))
    def test_retired_instruction_proves_execution(self):
        v=self.check(0x00010001|1<<24)
        self.assertTrue(v['cpu_executing']);self.assertTrue(v['usable']);self.assertIsNone(v['note'])
    def test_clear_retire_bit_is_inconclusive_not_negative(self):
        v=self.check(0x00010001)
        self.assertTrue(v['usable'],'nothing invalidates the probe, it just reached no verdict')
        self.assertIsNone(v['cpu_executing'],
                          'a clear S_RETIRE_ST must never be reported as "not executing"')
        self.assertIn('inconclusive',v['note'])
    def test_core_halted_elsewhere_makes_the_probe_meaningless(self):
        v=self.check(0x00010001|1<<17|1<<1)
        self.assertIsNone(v['cpu_executing']);self.assertFalse(v['usable'])
        self.assertIn('another debug session',v['note'])
    def test_probe_ignores_the_retire_bit_read_before_the_delay(self):
        # S_RETIRE_ST read-to-clear: only the second read can say anything about the interval.
        v=d.interpret_retire_probe(True,d.decode_dhcsr(0x00010001))
        self.assertIsNone(v['cpu_executing'])

class ErrorChainTests(unittest.TestCase):
    def test_cleanup_failure_preserves_primary_error(self):
        try:
            try:raise ValueError('read failed')
            except ValueError as e:raise RuntimeError('restore failed') from e
        except RuntimeError as e:
            self.assertEqual(d.error_chain(e),['RuntimeError: restore failed','ValueError: read failed'])

class TargetIdentityTests(unittest.TestCase):
    """The device-family gate runs before any write, under BOTH probes."""
    profile={'idcode_address':'0x5c001000','expected_device_id':'0x483'}
    def test_wrong_family_refuses_flash_gate(self):
        class GdbBackend:
            def evaluate(self,expression):
                self.expression=expression
                return '0x10010450'
        with self.assertRaisesRegex(RuntimeError,'identity mismatch'):
            d.check_target(GdbBackend(),self.profile)
    def test_matching_family_keeps_revision(self):
        class GdbBackend:
            def evaluate(self,expression):return '0x10010483'
        result=d.check_target(GdbBackend(),self.profile)
        self.assertEqual(result['revision_id'],'0x1001')
        self.assertEqual(result['device_id'],'0x483')
    def test_the_gdb_backend_is_asked_for_a_dereferenced_pointer(self):
        # A bare numeric expression would evaluate to the ADDRESS, so the device id would look
        # like 0x5c001000 and every flash attempt would be refused.
        class GdbBackend:
            def __init__(self):self.expressions=[]
            def evaluate(self,expression):self.expressions.append(expression);return '0x10010483'
        backend=GdbBackend()
        d.check_target(backend,self.profile)
        self.assertEqual(backend.expressions,['*(unsigned int *)0x5c001000'])
    def test_the_openocd_backend_uses_its_own_memory_read(self):
        # Built with __new__ like the other OpenOCD fakes: the production class decides which
        # read to use, and the real `command()` is replaced so nothing touches a socket.
        backend=d.OpenOCD.__new__(d.OpenOCD)
        backend.commands=[]
        backend.command=lambda text:backend.commands.append(text) or '0x10010483'
        result=d.check_target(backend,self.profile)
        self.assertEqual(backend.commands,['read_memory 0x5c001000 32 1'])
        self.assertEqual(result['device_id'],'0x483')
    def test_a_profile_without_an_identity_stops_before_flashing(self):
        """A gate with nothing to compare against must stop, and say which keys it wanted.

        Reached by `flash` right before Flash is written, so the failure mode to avoid is not a
        confusing message but a KeyError, or worse, a fallback to the part this package knows best.
        """
        class GdbBackend:
            def evaluate(self,expression):raise AssertionError('must not read the target')
        with self.assertRaises(RuntimeError) as caught:
            d.check_target(GdbBackend(),{})
        message=str(caught.exception)
        self.assertIn('idcode_address',message)
        self.assertIn('expected_device_id',message)
        # The message has to say what to write instead, and the known part names are the answer.
        self.assertIn('stm32f407ighx',message)
    def test_a_chip_name_is_enough_for_the_flash_gate(self):
        """The table's answer has to satisfy the gate too, not only `identify`."""
        class GdbBackend:
            def __init__(self):self.expressions=[]
            def evaluate(self,expression):self.expressions.append(expression);return '0x10010413'
        backend=GdbBackend()
        result=d.check_target(backend,{'chip':'stm32f407ighx'})
        self.assertEqual(backend.expressions,['*(unsigned int *)0xe0042000'])
        self.assertEqual(result['device_id'],'0x413')
