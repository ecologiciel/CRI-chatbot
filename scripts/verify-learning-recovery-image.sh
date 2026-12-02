#!/usr/bin/env bash
# Compare selected runtime files; does not prove byte-identical images or full restore.
set -Eeuo pipefail
container=${1:?container required}
image=${2:?reconstructed image required}
[[ $(docker inspect -f '{{.State.Running}}' "$container") == true ]]
[[ $(docker inspect -f '{{len .Mounts}}' "$container") == 0 ]]
docker image inspect "$image" | python3 -c 'import json,sys; c=json.load(sys.stdin)[0]["Config"]; env=c.get("Env") or []; assert set(env)=={"LANG=C.UTF-8","TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache"}; assert c["User"]=="cri" and c["WorkingDir"]=="/app"'
manifest='import hashlib,os,stat; roots=["/app","/usr/local/lib/python3.12/site-packages","/usr/local/bin","/opt/tiktoken-cache"]; h=hashlib.sha256(); n=0
for root in roots:
 if not os.path.exists(root): raise SystemExit("required path missing")
 for path,dirs,files in os.walk(root,followlinks=False):
  dirs[:]=sorted(d for d in dirs if d!="__pycache__"); files.sort()
  for name in files:
   p=os.path.join(path,name); st=os.lstat(p); h.update((p+"\0"+str(stat.S_IMODE(st.st_mode))+"\0"+str(st.st_uid)+":"+str(st.st_gid)+"\0").encode())
   if stat.S_ISLNK(st.st_mode): h.update(("link:"+os.readlink(p)).encode())
   elif stat.S_ISREG(st.st_mode):
    with open(p,"rb") as f:
     for chunk in iter(lambda:f.read(1048576),b""): h.update(chunk)
   else: raise SystemExit("unexpected file type")
   n+=1
print(n,h.hexdigest())'
before=$(docker exec --user root "$container" python -c "$manifest")
snapshot=$(docker run --rm --network none --user root --entrypoint python "$image" -c "$manifest")
after=$(docker exec --user root "$container" python -c "$manifest")
[[ "$before" == "$snapshot" && "$before" == "$after" ]] || { echo 'Recovery files differ or changed' >&2; exit 1; }
printf 'RECOVERY_SELECTED_FILES_MATCH %s\n' "$snapshot"
