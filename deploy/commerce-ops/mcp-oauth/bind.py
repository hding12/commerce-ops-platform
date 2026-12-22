"""OS 管理员将已验证的 OIDC subject 绑定到已签发的持续授权。"""
import argparse
import fcntl
import json
import os
from pathlib import Path
from gateway import NAME, TOKEN, atomic_private, private_read


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',required=True)
    parser.add_argument('--subject',required=True)
    parser.add_argument('--name',required=True)
    parser.add_argument('--token-file',required=True)
    parser.add_argument('--uid',type=int,required=True)
    args=parser.parse_args()
    if os.geteuid()!=0:
        raise SystemExit('仅允许 OS 管理员执行')
    if not 1<=len(args.subject)<=256 or any(ord(c)<32 for c in args.subject) or not NAME.fullmatch(args.name):
        raise SystemExit('绑定参数无效')
    root=Path(args.root)
    refresh=private_read(Path(args.token_file),512).decode().strip()
    if not TOKEN.fullmatch(refresh) or not refresh.startswith('r2.'):
        raise SystemExit('持续授权格式无效')
    lock=os.open(root/'bindings.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(lock,fcntl.LOCK_EX)
        bindings=json.loads(private_read(root/'bindings.json'))
        if args.subject in bindings or args.name in bindings.values() or (root/'grants'/(args.name+'.json')).exists():
            raise SystemExit('绑定已存在，请先核对，不覆盖原授权')
        target=root/'grants'/(args.name+'.json')
        atomic_private(target,{'refresh_token':refresh,'pending':False})
        os.chown(target,args.uid,-1)
        bindings[args.subject]=args.name
        atomic_private(root/'bindings.json',bindings)
        os.chown(root/'bindings.json',args.uid,-1)
        print(json.dumps({'bound':True,'name':args.name,'grant_id':refresh.split('.')[1]}))
    finally:
        os.close(lock)

if __name__=='__main__':
    main()
