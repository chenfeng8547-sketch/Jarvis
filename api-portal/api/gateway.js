import { createHmac, createCipheriv, createDecipheriv, randomBytes, timingSafeEqual, randomUUID } from 'node:crypto';
import { put, get, del, list } from '@vercel/blob';
import { getCache } from '@vercel/functions';

const cache = () => getCache({namespace:'jarvis-gateway-v1'});
const mac = value => createHmac('sha256',process.env.BRIDGE_SECRET.trim()).update(value).digest('hex');
function equal(a,b) {
  if (typeof a !== 'string') return false;
  const actual = Buffer.from(a), expected = Buffer.from(b);
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}
function seal(value) {
  const iv=randomBytes(12), cipher=createCipheriv('aes-256-gcm',Buffer.from(mac('payload'),'hex'),iv);
  const body=Buffer.concat([cipher.update(JSON.stringify(value),'utf8'),cipher.final()]);
  return Buffer.concat([iv,cipher.getAuthTag(),body]).toString('base64');
}
function open(value) {
  const bytes=Buffer.from(value,'base64');
  const cipher=createDecipheriv('aes-256-gcm',Buffer.from(mac('payload'),'hex'),bytes.subarray(0,12));
  cipher.setAuthTag(bytes.subarray(12,28));
  return JSON.parse(Buffer.concat([cipher.update(bytes.subarray(28)),cipher.final()]).toString());
}
function validTicket(ticket,purpose,limit) {
  const [ts,nonce,sig]=String(ticket||'').split('.');
  const left=Number(ts)-Date.now()/1000;
  return left>0 && left<=limit+15 && /^[0-9a-f]{32}$/.test(nonce||'') && equal(sig,mac(purpose+':'+ts+'.'+nonce));
}
async function read(req,max) {
  const chunks=[];let n=0;
  for await(const chunk of req){n+=chunk.length;if(n>max)throw Error('large');chunks.push(chunk);}
  return Buffer.concat(chunks);
}
export const config={api:{bodyParser:false}};
export default async function handle(req,res){
  res.setHeader('Cache-Control','no-store');
  const route=String(req.query.r||'').replace(/^\/+|\/+$/g,'');
  const auth=(req.headers.authorization||'').replace(/^Bearer /,'');
  const error=(code,detail)=>res.status(code).json({detail});
  try{
    if(!process.env.BRIDGE_SECRET)return error(503,'服务尚未配置');
    if(route==='login' && req.method==='POST'){
      if(!validTicket(auth,'login',300))return error(401,'请从 Jarvis 重新打开管理页');
      const t=Math.floor(Date.now()/1000)+8*3600+'.'+randomBytes(16).toString('hex');
      res.setHeader('Set-Cookie','__Host-jarvis='+t+'.'+mac('session:'+t)+'; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=28800');
      return res.status(200).json({ok:true});
    }
    const c=cache();
    if(route==='bridge/poll' && req.method==='POST'){
      if(!equal(auth,mac('connector')))return error(401,'连接凭据无效');
      await c.set('online',Date.now(),{ttl:45});
      if(req.headers['x-scan']==='1'){
        const {blobs}=await list({prefix:'reply/',limit:100});
        const stale=blobs.filter(blob=>Date.now()-blob.uploadedAt.getTime()>120000);
        if(stale.length)await del(stale.map(blob=>blob.url));
      }else if(!await c.get('work'))return res.json([]);
      const {blobs}=await list({prefix:'queue/',limit:20});
      const jobs=[];
      for(const b of blobs){
        if(Date.now()-b.uploadedAt.getTime()>55000){await del(b.url);continue;}
        const data=await get(b.pathname,{access:'private',useCache:false});
        if(data?.stream){jobs.push(open(await new Response(data.stream).text()));break;}
      }
      return res.json(jobs);
    }
    if(route==='bridge/result' && req.method==='POST'){
      if(!equal(auth,mac('connector')))return error(401,'连接凭据无效');
      const msg=JSON.parse((await read(req,4200000)).toString());
      if(!/^[0-9a-f-]{36}$/.test(msg.id))return error(422,'编号无效');
      const payload=seal(msg);
      if(payload.length>1750000){
        await put('reply/'+msg.id,payload,{access:'private',allowOverwrite:true});
        await c.set('r:'+msg.id,'blob',{ttl:65});
      }else await c.set('r:'+msg.id,payload,{ttl:65});
      await del('queue/'+msg.id);
      return res.json({ok:true});
    }
    const admin=route==='keys'||route==='keys/options'||/^keys\/[0-9a-f-]{36}$/.test(route);
    if(admin){
      const cookie=(req.headers.cookie||'').split('; ').find(v=>v.startsWith('__Host-jarvis='))?.split('=')[1];
      if(!validTicket(cookie,'session',28800))return error(401,'请从 Jarvis 的「管理 API Keys」进入');
      if(!['GET','POST','DELETE'].includes(req.method))return error(405,'方法不支持');
      if(req.method!=='GET' && req.headers['x-jarvis-ui']!=='1')return error(403,'请求来源无效');
    }else{
      if(!/^v1\/(projects(\/[a-f0-9]{32}\/review)?|desktop\/requests(\/[a-f0-9-]{36})?|speech\/(transcriptions|synthesis))$/.test(route))
        return error(404,'接口不存在');
      const m=/^jv1_([a-f0-9]{48})_([a-f0-9]{32})$/.exec(auth);
      if(!m||!equal(m[2],mac('api:'+m[1]).slice(0,32)))return error(401,'需要有效的公网 API Key');
      if(!['GET','POST'].includes(req.method))return error(405,'方法不支持');
    }
    if(!await c.get('online'))return error(503,'电脑上的 Jarvis 尚未连接，请开启公网 API');
    const id=randomUUID(), deadline=Date.now()+48000;
    const body=await read(req,route.endsWith('transcriptions')?964096:8192);
    const job={id,deadline,route,method:req.method,auth:admin?'':auth,body:body.toString('base64')};
    await put('queue/'+id,seal(job),{access:'private',addRandomSuffix:false});
    try{
      await c.set('work',Date.now(),{ttl:50});
      for(let pause=300;Date.now()<deadline;pause=Math.min(pause+200,1250)){
        await new Promise(r=>setTimeout(r,pause));
        let reply=await c.get('r:'+id);
        if(!reply)continue;
        if(reply==='blob'){
          const data=await get('reply/'+id,{access:'private',useCache:false});
          if(!data?.stream)continue;
          reply=await new Response(data.stream).text();await del('reply/'+id);
        }
        const result=open(reply);
        res.setHeader('Content-Type',result.type==='audio/wav'?'audio/wav':'application/json; charset=utf-8');
        return res.status(result.status).send(Buffer.from(result.body,'base64'));
      }
      return error(504,'电脑未及时返回，请检查 Jarvis；桌面请求重试请复用原编号');
    }finally{await del(['queue/'+id,'reply/'+id]).catch(()=>{});}
  }catch(e){return error(e.message==='large'?413:503,e.message==='large'?'请求过大':'云端中转暂不可用');}
}

