"""Manually unlocked supervisor; secrets travel through anonymous pipes only."""
import argparse
import asyncio
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from . import credentials

MAX_PAYLOAD = 1024 * 1024
SECRET_ENV = {'AMP_API_KEY','AMP_KEY_FILE','OPENROUTER_API_KEY','OPENROUTER_KEY_FILE',
              'TG_BOT_CONFIG','TG_CONFIG_FILE','tg_phone_number','tg_app_id','tg_api_hash','tg_session',
              'ZAI_API_KEY','ZAI_KEY_FILE','GLM_API_KEY','OPENAI_API_KEY'}


def _no_core():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)


def _wait_fd(fd, deadline, writing=False):
    remaining=deadline-time.monotonic()
    if remaining<=0:
        raise TimeoutError('Credential transfer timed out')
    readable,writable,_=select.select([] if writing else [fd],[fd] if writing else [],[],remaining)
    if not (writable if writing else readable):
        raise TimeoutError('Credential transfer timed out')


def _read_exact(fd, count, deadline):
    out = bytearray()
    while len(out) < count:
        _wait_fd(fd,deadline)
        try:chunk = os.read(fd, count-len(out))
        except BlockingIOError:continue
        if not chunk:
            raise ValueError('Incomplete credential transfer')
        out.extend(chunk)
    return bytes(out)


def read_packet(fd, timeout=15):
    try:
        os.set_blocking(fd,False)
        deadline=time.monotonic()+timeout
        size = struct.unpack('!I', _read_exact(fd,4,deadline))[0]
        if not 0 < size <= MAX_PAYLOAD:
            raise ValueError('Invalid credential transfer size')
        result = json.loads(_read_exact(fd,size,deadline))
        if not isinstance(result,dict):
            raise ValueError('Invalid credential transfer')
        return result
    finally:
        os.close(fd)


def write_packet(fd, payload, timeout=15):
    try:
        raw = json.dumps(payload,separators=(',',':')).encode()
        if not 0 < len(raw) <= MAX_PAYLOAD:
            raise ValueError('Invalid credential transfer size')
        raw = struct.pack('!I',len(raw)) + raw
        os.set_blocking(fd,False)
        deadline=time.monotonic()+timeout
        while raw:
            _wait_fd(fd,deadline,writing=True)
            try:written = os.write(fd,raw)
            except BlockingIOError:continue
            raw = raw[written:]
    finally:
        os.close(fd)


def control_directory(layout):
    digest = hashlib.sha256(str(Path(layout.root).resolve()).encode()).hexdigest()[:20]
    return Path('/tmp') / f'tgr-{os.getuid()}-{digest}'


def _private_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('Unsafe runtime control directory')


def _command(layout, command, timeout=2):
    directory=control_directory(layout)
    try:
        _private_directory(directory)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(directory/'control.sock'))
            sock.sendall(command.encode()+b'\n')
            response=sock.recv(256)
            return response == b'OK\n'
    except (OSError,RuntimeError):
        return False


def status(layout):
    return _command(layout,'status')


def _runtime_locked(layout):
    directory=control_directory(layout)
    _private_directory(directory)
    try:fd=os.open(directory/'lifetime.lock',os.O_RDWR|getattr(os,'O_NOFOLLOW',0))
    except FileNotFoundError:return False
    except OSError:raise RuntimeError('Unable to verify unlocked runtime state') from None
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return True
        return False
    finally:os.close(fd)


def running(layout):
    """Includes an unlocked supervisor whose control socket is unavailable."""
    return status(layout) or _runtime_locked(layout)


def stop(layout):
    # A missing socket is not evidence of stopped workers when the lifetime lock
    # remains held. Never replace authenticated control with a PID-only kill.
    acknowledged=_command(layout,'stop',timeout=15)
    if not acknowledged:
        if _runtime_locked(layout):
            raise RuntimeError('Unlocked runtime did not acknowledge shutdown')
        return False
    deadline=time.monotonic()+5
    while _runtime_locked(layout):
        if time.monotonic()>=deadline:
            raise RuntimeError('Unlocked runtime has not finished shutdown')
        time.sleep(.05)
    return True


def _layout_values(layout):
    return {name:str(getattr(layout,name)) for name in ('root','data','logs','python','project')}


def start(layout,payload,environment=None):
    if environment is None:
        from .macos import environment as get_environment
        environment=get_environment(layout)
    env={k:str(v) for k,v in environment.items() if k not in SECRET_ENV}
    credentials.validate(payload, require_zai=env.get('TG_ANALYSIS_BACKEND') == 'glm_approved')
    env.update(TG_VAULT_REQUIRED='1',TG_MAC_HOME=str(layout.root))
    directory=control_directory(layout)
    _private_directory(directory)
    # Parent is allowed to report status; only the child claims the lifetime lock.
    if running(layout):
        raise RuntimeError('Telegram Reader is already unlocked')
    read_fd,write_fd=os.pipe()
    ack_read,ack_write=os.pipe()
    process=None
    try:
        layout.logs.mkdir(parents=True,mode=0o700,exist_ok=True)
        log_path=layout.logs/'unlocked.log'
        log_fd=os.open(log_path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
        os.fchmod(log_fd,0o600)
        with os.fdopen(log_fd,'ab') as log:
            process=subprocess.Popen([str(layout.python),'-m','tg_assistant.secure_runtime','supervisor',str(read_fd),str(ack_write)],
              cwd=layout.project,env=env,pass_fds=(read_fd,ack_write),stdin=subprocess.DEVNULL,
              stdout=log,stderr=log,start_new_session=True)
        os.close(read_fd);read_fd=None
        os.close(ack_write);ack_write=None
        transfer_fd=write_fd;write_fd=None
        write_packet(transfer_fd,{'layout':_layout_values(layout),'credentials':payload})
        import selectors
        with selectors.DefaultSelector() as selector:
            selector.register(ack_read,selectors.EVENT_READ)
            if not selector.select(55) or os.read(ack_read,256)!=b'OK\n':
                raise RuntimeError('Unable to unlock Telegram Reader; check the private runtime log')
        return True
    except BaseException:
        if process is not None:
            try:os.killpg(process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            try:process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:os.killpg(process.pid,signal.SIGKILL)
                except ProcessLookupError:pass
                process.wait(timeout=5)
        raise
    finally:
        for fd in (read_fd,write_fd,ack_read,ack_write):
            if fd is not None:
                try:os.close(fd)
                except OSError:pass


def _spawn_worker(role,payload,layout):
    read_fd,write_fd=os.pipe()
    watch_read,watch_write=os.pipe()
    if role == 'collector':
        child_payload={'telegram':payload['telegram'], 'collector_bot_id':payload['bot']['bot_id']}
    else:
        child_payload={'bot':payload['bot']}
        if os.environ.get('TG_ANALYSIS_BACKEND') == 'glm_approved':
            child_payload['zai']=payload['zai']
    process=None
    try:
        process=subprocess.Popen([str(layout.python),'-m','tg_assistant.secure_runtime','worker',role,str(read_fd),str(watch_read)],
          cwd=layout.project,pass_fds=(read_fd,watch_read),stdin=subprocess.DEVNULL,start_new_session=True)
        os.close(read_fd);read_fd=None
        os.close(watch_read);watch_read=None
        transfer_fd=write_fd;write_fd=None
        write_packet(transfer_fd,child_payload)
        return {'process':process,'watch':watch_write,'started':time.monotonic()}
    except BaseException:
        if process is not None:
            _kill_worker({'process':process,'watch':watch_write})
            watch_write=None
        raise
    finally:
        for fd in (read_fd,write_fd,watch_read):
            if fd is not None:
                try:os.close(fd)
                except OSError:pass
        if process is None:
            os.close(watch_write)


def _kill_worker(worker):
    process=worker['process']
    try:os.killpg(process.pid,signal.SIGTERM)
    except ProcessLookupError:pass
    try:process.wait(timeout=3)
    except subprocess.TimeoutExpired:pass
    # Leader exit does not establish that other descendants have exited.
    try:os.killpg(process.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    try:process.wait(timeout=3)
    except subprocess.TimeoutExpired:pass
    os.close(worker['watch'])


def _supervisor(payload_fd,ack_fd):
    from types import SimpleNamespace
    _no_core()
    workers={};listener=None;lock=None;path=None;stopping=False;acked=False;payload=None;model_server=None
    def request_stop(*_):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,request_stop)
    signal.signal(signal.SIGINT,request_stop)
    try:
        packet=read_packet(payload_fd)
        from .backend import approval_required
        payload=packet['credentials'];credentials.validate(payload, require_zai=approval_required())
        values=packet['layout']
        layout=SimpleNamespace(**{k:Path(values[k]) for k in ('root','data','logs','python','project')})
        directory=control_directory(layout);_private_directory(directory)
        lock_fd=os.open(directory/'lifetime.lock',os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0),0o600)
        lock=os.fdopen(lock_fd,'a+')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        path=directory/'control.sock'
        if path.exists() or path.is_symlink():path.unlink()
        listener=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        listener.bind(str(path));path.chmod(0o600);listener.listen(4);listener.settimeout(0.2)
        if approval_required():
            from .store import Store
            store = Store(layout.data/'messages.sqlite3')
            try:
                store.require_selected_storage(payload['bot']['bot_id'])
            finally:
                store.db.close()
        else:
            from .local_ollama import Client, OwnedServer
            model_server=OwnedServer.from_environment(layout.root/'ollama-runtime')
            model_server.start()
            with Client.from_environment() as client:client.verify()
        for role in ('collector','bot'):
            workers[role]=_spawn_worker(role,payload,layout)
        time.sleep(0.15)
        if any(w['process'].poll() is not None for w in workers.values()):
            raise RuntimeError('Worker failed during startup')
        os.write(ack_fd,b'OK\n');os.close(ack_fd);ack_fd=None;acked=True
        failures={role:[] for role in workers};retry_at={};stop_connection=None
        while not stopping:
            if model_server is not None and model_server.process.poll() is not None:
                stopping=True;break
            try:
                connection,_=listener.accept()
                connection.settimeout(1)
                command=connection.recv(32)
                if command==b'stop\n':
                    stop_connection=connection;stopping=True
                else:
                    connection.sendall(b'OK\n' if command==b'status\n' else b'NO\n')
                    connection.close()
            except (socket.timeout,ConnectionError):pass
            now=time.monotonic()
            for role in ('collector','bot'):
                worker=workers.get(role)
                if worker is not None and worker['process'].poll() is not None:
                    _kill_worker(workers.pop(role))
                    failures[role]=[t for t in failures[role] if now-t<60]+[now]
                    if len(failures[role])>=3:
                        stopping=True;break
                    retry_at[role]=now+min(30,2**len(failures[role]))
                if role not in workers and not stopping and now>=retry_at.get(role,float('inf')):
                    workers[role]=_spawn_worker(role,payload,layout)
        for worker in workers.values():_kill_worker(worker)
        workers.clear();payload.clear()
        if model_server is not None:
            model_server.stop();model_server=None
        if stop_connection:
            try:stop_connection.sendall(b'OK\n')
            except OSError:pass
            stop_connection.close()
    except BaseException:
        # Exception messages can contain credential values, so never log their repr.
        print('Unlocked runtime stopped or failed to start.',flush=True)
        if ack_fd is not None:
            try:os.write(ack_fd,b'NO\n')
            except OSError:pass
    finally:
        for worker in workers.values():_kill_worker(worker)
        if model_server is not None:model_server.stop()
        if payload is not None:payload.clear()
        if listener:listener.close()
        if path is not None:
            try:path.unlink()
            except FileNotFoundError:pass
        if lock:lock.close()
        if ack_fd is not None:os.close(ack_fd)


def _worker(role,payload_fd,watch_fd):
    _no_core()
    try:
        payload=read_packet(payload_fd)
        credentials.validate_worker(payload,role)
        if role == 'bot' and os.environ.get('TG_ANALYSIS_BACKEND') == 'glm_approved' and 'zai' not in payload:
            raise ValueError('Z.ai credentials are required')
        credentials.install(payload)
        payload.clear()
    except Exception:
        print('Invalid unlocked worker configuration.',flush=True)
        return 1
    def lost_parent():
        try:
            while os.read(watch_fd,1):pass
        finally:
            # Parent may die ungracefully; the entire group includes any active descendants.
            os.killpg(os.getpgrp(),signal.SIGKILL)
    threading.Thread(target=lost_parent,daemon=True).start()
    def terminate(*_):
        credentials.clear()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate)
    signal.signal(signal.SIGINT,terminate)
    try:
        import logging
        logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
        logging.getLogger('telethon').setLevel(logging.WARNING)
        if role=='collector':
            from .collector import main
            asyncio.run(main())
        elif role=='bot':
            from .bot import main
            main()
        else:raise ValueError('Invalid worker')
    except Exception:
        print('Unlocked worker stopped; check configuration and connectivity.',flush=True)
        return 1
    finally:credentials.clear()
    return 0


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('mode',choices=('supervisor','worker'))
    parser.add_argument('arguments',nargs='+')
    args=parser.parse_args()
    if args.mode=='supervisor':_supervisor(*map(int,args.arguments))
    else:sys.exit(_worker(args.arguments[0],*map(int,args.arguments[1:])))


if __name__=='__main__':main()
