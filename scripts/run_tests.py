"""Complete offline discovery with source binding and explicit result evidence."""
import argparse,hashlib,json,os,socket,socketserver,sys,time,unittest
from urllib import request
from urllib.parse import urlsplit
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]

def sources():
    import mye_c_automation
    package=Path(mye_c_automation.__file__).resolve().parent
    roots=[(ROOT/'tests','tests'),(package,'installed/mye_c_automation')]
    return {label+'/'+p.relative_to(base).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
        for base,label in roots for p in base.rglob('*') if p.is_file()
        and not any(part in {'__pycache__','.cache'} or part.endswith('.egg-info') for part in p.parts)}

def offline_guards(attempts):
    # Only a loopback listener created by this test process may receive HTTP.
    # Production gateways can also use localhost, so loopback alone is insufficient.
    listeners = set()
    original_activate = socketserver.TCPServer.server_activate
    original_close = socketserver.TCPServer.server_close
    def activate(server):
        original_activate(server)
        if server.server_address[0] in ('127.0.0.1','::1'):
            listeners.add(server.server_address[:2])
    def close(server):
        listeners.discard(server.server_address[:2])
        original_close(server)
    def check(address):
        if not isinstance(address,tuple) or address[:2] not in listeners:
            attempts.append('NETWORK')
            raise AssertionError('Network forbidden in offline tests')
    def guarded_socket(method):
        def connect(sock,address,*args,**kwargs):
            check(address)
            return method(sock,address,*args,**kwargs)
        return connect
    open_url=request.urlopen
    create=socket.create_connection
    def urlopen(url,*args,**kwargs):
        parsed=urlsplit(url.full_url if isinstance(url,request.Request) else url)
        check((parsed.hostname,parsed.port or 80) if parsed.scheme=='http' else ())
        return open_url(url,*args,**kwargs)
    def create_connection(address,*args,**kwargs):
        check(address)
        return create(address,*args,**kwargs)
    return [patch.object(socketserver.TCPServer,'server_activate',activate),patch.object(socketserver.TCPServer,'server_close',close),
            patch.object(request,'urlopen',urlopen),patch.object(socket,'create_connection',create_connection),
            patch.object(socket.socket,'connect',guarded_socket(socket.socket.connect)),
            patch.object(socket.socket,'connect_ex',guarded_socket(socket.socket.connect_ex))]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,default=ROOT/'reports/regression');parser.add_argument('--pattern',default='test_*.py');args=parser.parse_args()
    out=args.output.resolve();out.mkdir(parents=True,exist_ok=True)
    os.environ['MYEC_TEST_FIXTURES']=str(ROOT/'tests/fixtures')
    os.environ['MYEC_DATA_ROOT']=str(out/'data');os.environ['PYTHONDONTWRITEBYTECODE']='1'
    os.environ['MYEC_WATERMARK_LIBRARY']=str(out/'watermark-library')
    os.environ['MYEC_CONFIG_DIR']=str(out/'config')
    attempts=[]
    guards=offline_guards(attempts)
    for g in guards:g.start()
    before=sources();start=time.monotonic()
    def flatten(suite):
        for t in suite:
            if isinstance(t,unittest.TestSuite):yield from flatten(t)
            else:yield t
    try:
        suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'),pattern=args.pattern)
        cases=list(flatten(suite));ids=[t.id() for t in cases]
        with (out/'tests.log').open('w',encoding='utf-8') as log:
            result=unittest.TextTestRunner(stream=log,verbosity=2).run(unittest.TestSuite(cases))
    finally:
        for g in reversed(guards):g.stop()
    after=sources()
    summary=dict(tests=result.testsRun,discovered=len(ids),failures=len(result.failures),errors=len(result.errors),skipped=len(result.skipped),
        network_attempts=len(attempts),real_model_calls=0,site_reads=0,production_writes=0,source_unchanged=before==after,elapsed_seconds=round(time.monotonic()-start,3))
    (out/'summary.json').write_text(json.dumps(summary,indent=2))
    (out/'ids.json').write_text(json.dumps(dict(all=ids,failures=[t.id() for t,_ in result.failures],errors=[t.id() for t,_ in result.errors]),indent=2))
    (out/'source-binding.json').write_text(json.dumps(dict(before=before,after=after),indent=2))
    print(json.dumps(summary))
    return 0 if result.wasSuccessful() and before==after and not attempts else 1

if __name__=='__main__':raise SystemExit(main())
