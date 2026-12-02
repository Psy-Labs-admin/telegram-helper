import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch,MagicMock
from tg_assistant import secure_runtime as runtime
from test_credentials import bundle


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.server = self.enterContext(patch('tg_assistant.local_ollama.OwnedServer.from_environment')).return_value
        self.server.process.poll.return_value = None
        self.enterContext(patch('tg_assistant.local_ollama.Client.from_environment'))

    def test_packet_roundtrip_and_fd_closed(self):
        read,write=os.pipe()
        runtime.write_packet(write,bundle())
        self.assertEqual(runtime.read_packet(read),bundle())
        with self.assertRaises(OSError):os.fstat(read)
        with self.assertRaises(OSError):os.fstat(write)

    def test_packet_size_eof_malformed(self):
        for raw in (b'',struct.pack('!I',runtime.MAX_PAYLOAD+1),struct.pack('!I',20)+b'{}',struct.pack('!I',1)+b'x',struct.pack('!I',2)+b'[]'):
            read,write=os.pipe();os.write(write,raw);os.close(write)
            with self.assertRaises((ValueError,json.JSONDecodeError)):runtime.read_packet(read)

    def test_write_oversize(self):
        read,write=os.pipe()
        try:
            with self.assertRaises(ValueError):runtime.write_packet(write,{'data':'a'*runtime.MAX_PAYLOAD})
            self.assertEqual(os.read(read,1),b'')
        finally:os.close(read)

    def layout(self,directory):
        root=Path(directory)
        return SimpleNamespace(root=root,data=root/'data',logs=root/'logs',python=Path(sys.executable),project=root)

    def test_short_private_socket_and_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory+'/'+'a'*150)
            path=runtime.control_directory(layout)
            try:
                self.assertLess(len(str(path/'control.sock')),104)
                self.assertFalse(runtime.status(layout))
                self.assertFalse(runtime.stop(layout))
                self.assertEqual(path.stat().st_mode&0o777,0o700)
                path.chmod(0o755)
                self.assertFalse(runtime.status(layout))
            finally:path.rmdir()

    def test_symlink_control_dir_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'link';path.symlink_to(directory,target_is_directory=True)
            with self.assertRaises(RuntimeError):runtime._private_directory(path)

    def test_worker_spawn_only_subset_in_pipe_not_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory)
            fake=MagicMock(pid=10000000)
            packets=[]
            with patch.object(runtime.subprocess,'Popen',return_value=fake) as popen,patch.object(runtime,'write_packet',side_effect=lambda fd,p:(packets.append(p),os.close(fd))):
                worker=runtime._spawn_worker('collector',bundle(),layout)
                os.close(worker['watch'])
            self.assertEqual(set(packets[0]),{'telegram', 'collector_bot_id'})
            self.assertNotIn('synthetic',str(popen.call_args))
            self.assertTrue(popen.call_args.kwargs['start_new_session'])

    def test_kill_group_even_if_leader_exited(self):
        read,write=os.pipe();process=MagicMock(pid=123456)
        try:
            with patch.object(runtime.os,'killpg') as kill:
                runtime._kill_worker({'process':process,'watch':write})
                self.assertEqual(kill.call_args_list[0].args,(123456,signal.SIGTERM))
                self.assertEqual(kill.call_args_list[1].args,(123456,signal.SIGKILL))
        finally:os.close(read)

    def test_lifetime_lock_blocks_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            runtime._private_directory(control)
            read,write=os.pipe();ack_read,ack_write=os.pipe()
            runtime.write_packet(write,{'layout':runtime._layout_values(layout),'credentials':bundle()})
            with (control/'lifetime.lock').open('a+') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(runtime,'_no_core'),patch.object(runtime.signal,'signal'),patch.object(runtime,'_spawn_worker') as spawn:
                    runtime._supervisor(read,ack_write)
                    spawn.assert_not_called()
                self.assertEqual(os.read(ack_read,256),b'NO\n')
            os.close(ack_read)
            (control/'lifetime.lock').unlink();control.rmdir()

    def test_supervisor_status_stop_and_secrets_absent_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            read,write=os.pipe();ack_read,ack_write=os.pipe()
            runtime.write_packet(write,{'layout':runtime._layout_values(layout),'credentials':bundle()})
            workers=[]
            def spawn(*_):
                fake=MagicMock(pid=99999999);fake.poll.return_value=None
                worker={'process':fake,'watch':-1,'started':time.monotonic()};workers.append(worker);return worker
            with patch.object(runtime,'_no_core'),patch.object(runtime.signal,'signal'),patch.object(runtime,'_spawn_worker',side_effect=spawn),patch.object(runtime,'_kill_worker') as kill:
                thread=threading.Thread(target=runtime._supervisor,args=(read,ack_write));thread.start()
                self.assertEqual(os.read(ack_read,256),b'OK\n')
                self.assertTrue(runtime.status(layout))
                self.assertTrue(runtime.stop(layout))
                thread.join(3);self.assertFalse(thread.is_alive())
                self.assertEqual(kill.call_count,2)
            os.close(ack_read)
            for file in control.iterdir():
                self.assertNotIn('synthetic',file.read_text());file.unlink()
            control.rmdir()

    def test_start_removes_secret_env_and_only_fd_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            observed=[]
            def popen(arguments,**options):
                observed.append((arguments,options))
                os.write(options['pass_fds'][1],b'OK\n')
                return MagicMock(pid=99999999)
            with patch.object(runtime,'status',return_value=False),patch.object(runtime.subprocess,'Popen',side_effect=popen),patch.object(runtime,'write_packet',side_effect=lambda fd,p:os.close(fd)):
                self.assertTrue(runtime.start(layout,bundle(),{'PATH':'/usr/bin','AMP_API_KEY':'synthetic-leak','tg_api_hash':'synthetic-leak'}))
            arguments,options=observed[0]
            self.assertNotIn('synthetic',str(arguments))
            self.assertNotIn('synthetic',str(options['env']))
            self.assertEqual(options['env']['TG_VAULT_REQUIRED'],'1')
            self.assertTrue(options['start_new_session'])
            self.assertEqual((layout.logs/'unlocked.log').stat().st_mode&0o777,0o600)
            control.rmdir()

    def test_dead_supervisor_watchdog_removes_worker_and_amp_group(self):
        code = '''import sys,types,time,os,subprocess
from tg_assistant.secure_runtime import _worker
module=types.ModuleType('tg_assistant.collector')
async def main():
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
    os.write(int(sys.argv[3]),str(child.pid).encode()+b'\\n')
    time.sleep(60)
module.main=main
sys.modules['tg_assistant.collector']=module
_worker('collector',int(sys.argv[1]),int(sys.argv[2]))
'''
        read,write=os.pipe();watch_read,watch_write=os.pipe();notify_read,notify_write=os.pipe()
        env=dict(os.environ,TG_VAULT_REQUIRED='1')
        process=subprocess.Popen([sys.executable,'-c',code,str(read),str(watch_read),str(notify_write)],
          pass_fds=(read,watch_read,notify_write),env=env,start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        os.close(read);os.close(watch_read);os.close(notify_write)
        try:
            runtime.write_packet(write,{'telegram':bundle()['telegram'], 'collector_bot_id':2})
            import selectors
            with selectors.DefaultSelector() as selector:
                selector.register(notify_read,selectors.EVENT_READ)
                self.assertTrue(selector.select(5),'Synthetic worker did not start')
            descendant=int(os.read(notify_read,100).strip())
            os.close(watch_write);watch_write=None
            self.assertEqual(process.wait(timeout=5),-signal.SIGKILL)
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                state=subprocess.run(['ps','-o','stat=','-p',str(descendant)],capture_output=True,text=True).stdout.strip()
                if not state or state.startswith('Z'):break
                time.sleep(.05)
            else:self.fail('Synthetic Amp descendant survived parent EOF')
        finally:
            if watch_write is not None:os.close(watch_write)
            os.close(notify_read)
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            process.wait(timeout=5)

    def test_worker_failures_backoff_and_stop_after_three(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            read,write=os.pipe();ack_read,ack_write=os.pipe()
            runtime.write_packet(write,{'layout':runtime._layout_values(layout),'credentials':bundle()})
            spawned=[];counter=[0]
            def clock():counter[0]+=3;return counter[0]
            def spawn(role,*_):
                fake=MagicMock(pid=99999999)
                if role=='collector':fake.poll.return_value=None
                elif spawned.count('bot')==0:fake.poll.side_effect=[None,1,1,1]
                else:fake.poll.return_value=1
                spawned.append(role)
                return {'process':fake,'watch':-1,'started':counter[0]}
            with patch.object(runtime,'_no_core'),patch.object(runtime.signal,'signal'),patch.object(runtime,'_spawn_worker',side_effect=spawn),patch.object(runtime,'_kill_worker') as kill,patch.object(runtime.time,'monotonic',side_effect=clock):
                thread=threading.Thread(target=runtime._supervisor,args=(read,ack_write));thread.start()
                self.assertEqual(os.read(ack_read,256),b'OK\n')
                thread.join(5);self.assertFalse(thread.is_alive())
                self.assertEqual(spawned.count('bot'),3)
                self.assertEqual(spawned.count('collector'),1)
                self.assertEqual(kill.call_count,4)
            os.close(ack_read)
            (control/'lifetime.lock').unlink();control.rmdir()

    def test_pipe_transfer_deadlines_without_reader_or_writer(self):
        read,write=os.pipe()
        try:
            with self.assertRaises(TimeoutError):runtime.write_packet(write,{'data':'a'*100000},timeout=.03)
        finally:os.close(read)
        read,write=os.pipe()
        try:
            with self.assertRaises(TimeoutError):runtime.read_packet(read,timeout=.03)
        finally:os.close(write)

    def test_stop_does_not_claim_locked_runtime_stopped_without_control(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            runtime._private_directory(control)
            with (control/'lifetime.lock').open('a+') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertTrue(runtime.running(layout))
                with patch.object(runtime.subprocess,'Popen') as spawn:
                    with self.assertRaisesRegex(RuntimeError,'already unlocked'):runtime.start(layout,bundle(),{})
                    spawn.assert_not_called()
                with self.assertRaisesRegex(RuntimeError,'did not acknowledge'):runtime.stop(layout)
            self.assertFalse(runtime.stop(layout))
            (control/'lifetime.lock').unlink();control.rmdir()

    def test_private_amp_control_stdin_and_secure_shutdown(self):
        from tg_assistant import amp_model
        fake=MagicMock(returncode=0,stdout='ok')
        with patch.object(amp_model,'resolved_binary',return_value=Path('/synthetic/amp')),patch.object(amp_model.subprocess,'run',return_value=fake) as run:
            self.assertEqual(amp_model.private_run(['config'],Path('/tmp'),{},input_text='synthetic-key'),'ok')
            self.assertEqual(run.call_args.kwargs['input'],'synthetic-key')
            amp_model.private_run(['config'],Path('/tmp'),{})
            self.assertNotIn('input',run.call_args.kwargs)
        process=MagicMock(pid=123456)
        with patch.dict(os.environ,{'TG_VAULT_REQUIRED':'1'}),patch.object(amp_model,'_active',{process}),patch.object(amp_model.os,'kill') as kill,patch.object(amp_model.os,'killpg') as group:
            amp_model.shutdown_active()
            kill.assert_called_once_with(123456,signal.SIGTERM)
            group.assert_not_called()

    def test_malformed_worker_packet_rejected_before_install_or_network(self):
        with patch.object(runtime,'_no_core'),patch.object(runtime,'read_packet',return_value={'bot':{}}),patch.object(runtime.credentials,'install') as install:
            self.assertEqual(runtime._worker('bot',10,11),1)
            install.assert_not_called()

    def test_missing_local_model_starts_no_telegram_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            read,write=os.pipe();ack_read,ack_write=os.pipe()
            runtime.write_packet(write,{'layout':runtime._layout_values(layout),'credentials':bundle()})
            self.server.start.side_effect=RuntimeError('synthetic missing model')
            with patch.object(runtime,'_no_core'),patch.object(runtime.signal,'signal'),patch.object(runtime,'_spawn_worker') as spawn:
                runtime._supervisor(read,ack_write)
                spawn.assert_not_called()
                self.server.stop.assert_called_once()
                self.assertEqual(os.read(ack_read,256),b'NO\n')
            os.close(ack_read)
            (control/'lifetime.lock').unlink();control.rmdir()

    def test_model_death_stops_all_telegram_workers_without_cloud_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            layout=self.layout(directory);control=runtime.control_directory(layout)
            read,write=os.pipe();ack_read,ack_write=os.pipe()
            runtime.write_packet(write,{'layout':runtime._layout_values(layout),'credentials':bundle()})
            self.server.process.poll.return_value=1
            process=MagicMock();process.poll.return_value=None
            with patch.object(runtime,'_no_core'),patch.object(runtime.signal,'signal'), \
                    patch.object(runtime,'_spawn_worker',return_value={'process':process,'watch':-1}), \
                    patch.object(runtime,'_kill_worker') as kill:
                runtime._supervisor(read,ack_write)
                self.assertEqual(kill.call_count,2)
                self.server.stop.assert_called_once()
                self.assertEqual(os.read(ack_read,256),b'OK\n')
            os.close(ack_read)
            (control/'lifetime.lock').unlink();control.rmdir()
