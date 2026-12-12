import asyncio,json 
from napcat import NapCatClient 
async def main(): 
    async with NapCatClient(ws_url="ws://127.0.0.1:30011", token="xGjCMf-QEG6isHBK") as c: 
        fs = await c.get_friend_list() 
        out=[] 
        for f in fs or []: 
            g=lambda k: f.get(k,"") if isinstance(f,dict) else getattr(f,k,"") 
            out.append("%s | %s | %s" % (g("user_id"), g("nickname"), g("remark"))) 
        open("_friends.txt","w",encoding="utf-8").write("\n".join(out)) 
asyncio.run(main()) 
