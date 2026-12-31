// Separate owner control-plane signer. No network access, input bytes, or crypto service credential.
const HEX32=/^[0-9a-f]{32}$/;
const HEX64=/^[0-9a-f]{64}$/;
const KID=/^[A-Za-z0-9_-]{8,80}$/;
const PRODUCER=/^[a-z][a-z0-9-]{1,39}$/;
const enc=new TextEncoder();
const canon=v=>JSON.stringify(v,Object.keys(v).sort());
const valid=(r,x)=>typeof x==='string'&&r.test(x)&&!/[\r\n]/.test(x);
const exact=(v,keys)=>v&&Object.getPrototypeOf(v)===Object.prototype&&Object.keys(v).length===keys.length&&keys.every(k=>Object.hasOwn(v,k));
const b64=x=>btoa(String.fromCharCode(...new Uint8Array(x))).replace(/=+$/,'').replaceAll('+','-').replaceAll('/','_');
const bytes=x=>Uint8Array.from(x.match(/../g),n=>Number.parseInt(n,16));
const bodyKeys=['authorization_id','job_id','source_sha256','size_bytes'];
const response=(status,body)=>Response.json(body,{status,headers:{'cache-control':'no-store','x-content-type-options':'nosniff'}});
const deny=()=>response(403,{status:'denied'});
function guard(env,now) {
  return env?.VAULT_SOURCE_AUTHORIZER_ENABLED==='1'&&valid(HEX32,env.VAULT_SOURCE_AUTHORIZATION_ID)
    &&valid(HEX32,env.VAULT_SOURCE_AUTHORIZATION_JOB_ID)&&valid(HEX64,env.VAULT_SOURCE_AUTHORIZATION_SHA256)
    &&valid(/^[1-9][0-9]{0,6}$/,env.VAULT_SOURCE_AUTHORIZATION_SIZE_BYTES)&&Number(env.VAULT_SOURCE_AUTHORIZATION_SIZE_BYTES)<=8*1024*1024
    &&valid(/^[1-9][0-9]{0,11}$/,env.VAULT_SOURCE_AUTHORIZATION_NOT_AFTER)&&Number.isSafeInteger(now)&&now>0
    &&now<Number(env.VAULT_SOURCE_AUTHORIZATION_NOT_AFTER)&&Number(env.VAULT_SOURCE_AUTHORIZATION_NOT_AFTER)-now<=240
    &&valid(HEX32,env.VAULT_PRODUCER_INSTANCE)&&valid(PRODUCER,env.VAULT_PRODUCER_ID)
    &&valid(KID,env.VAULT_SOURCE_AUTHORIZATION_KID)&&valid(HEX64,env.VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY)
    &&valid(/^[0-9a-f]{96}$/,env.VAULT_SOURCE_AUTHORIZATION_PRIVATE_PKCS8_HEX);
}
function matches(input,env,now) {
  return guard(env,now)&&exact(input,bodyKeys)&&input.authorization_id===env.VAULT_SOURCE_AUTHORIZATION_ID
    &&input.job_id===env.VAULT_SOURCE_AUTHORIZATION_JOB_ID&&input.source_sha256===env.VAULT_SOURCE_AUTHORIZATION_SHA256
    &&Number.isSafeInteger(input.size_bytes)&&input.size_bytes===Number(env.VAULT_SOURCE_AUTHORIZATION_SIZE_BYTES);
}
export async function boundedInput(request,env,now=Math.floor(Date.now()/1000)){
  if(request.method!=='POST'||request.url!=='https://vault-source-authorizer.internal/v1/issue-approved-source'
    ||request.headers.get('content-type')!=='application/json'||['cookie','origin','authorization','cf-access-jwt-assertion','content-encoding','transfer-encoding'].some(x=>request.headers.has(x))
    ||request.signal.aborted||!guard(env,now)||!request.body)return null;
  const reader=request.body.getReader();let text='',length=0,timer;
  const decoder=new TextDecoder('utf-8',{fatal:true});
  try{
    const limit=new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('bounded')),1500);});
    for(;;){const {done,value}=await Promise.race([reader.read(),limit]);if(done)break;
      if(!(value instanceof Uint8Array)||(length+=value.byteLength)>512)return null;text+=decoder.decode(value,{stream:true});}
    text+=decoder.decode();const input=JSON.parse(text);
    return matches(input,env,now)?input:null;
  }catch{return null;}finally{clearTimeout(timer);try{void reader.cancel().catch(()=>{});}catch{}reader.releaseLock();}
}
// Only exact separately installed account-admin authorization may issue one
// permit. Durable terminal state is written before signing, even if the
// reply is lost. It contains only opaque IDs; never key, digest or permit.
export async function issueApprovedSource(input,env,state,now=()=>Math.floor(Date.now()/1000)){
  if(!state||typeof state.consume!=='function'||!matches(input,env,now()))return deny();
  try{
    // Verify configured independent private key corresponds to pinned public
    // key prior to spending the authorization. Import a nonextractable signer.
    const key=await crypto.subtle.importKey('pkcs8',bytes(env.VAULT_SOURCE_AUTHORIZATION_PRIVATE_PKCS8_HEX),'Ed25519',false,['sign']);
    const publicKey=await crypto.subtle.importKey('raw',bytes(env.VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY),'Ed25519',false,['verify']);
    const iat=now();if(!matches(input,env,iat)||iat+90>Number(env.VAULT_SOURCE_AUTHORIZATION_NOT_AFTER))return deny();
    const header={alg:'EdDSA',kid:env.VAULT_SOURCE_AUTHORIZATION_KID,typ:'hive-vault-source-authorization+jwt'};
    const claim={aud:'hive-vault-private-seal-producer',exp:iat+90,iat,instance:env.VAULT_PRODUCER_INSTANCE,iss:'hive-vault-owner-source-authorizer',job_id:input.job_id,producer:env.VAULT_PRODUCER_ID,purpose:'seal-approved-source',size_bytes:input.size_bytes,source_sha256:input.source_sha256};
    // Confirm key pairing with a domain-separated non-permit message first.
    const challenge=enc.encode('hive-vault-source-authorizer/key-pair/v1\n'+input.authorization_id);
    if(!await crypto.subtle.verify('Ed25519',publicKey,await crypto.subtle.sign('Ed25519',key,challenge),challenge))return deny();
    if(!matches(input,env,now())||!await state.consume(input.authorization_id,input.job_id))return deny();
    if(!matches(input,env,now())||now()>=iat+90)return response(503,{status:'uncertain-hold'});
    const unsigned=b64(enc.encode(canon(header)))+'.'+b64(enc.encode(canon(claim)));
    const signature=await crypto.subtle.sign('Ed25519',key,enc.encode(unsigned));
    if(!await crypto.subtle.verify('Ed25519',publicKey,signature,enc.encode(unsigned))||now()>=iat+90)return response(503,{status:'uncertain-hold'});
    return response(201,{status:'authorized',permit:unsigned+'.'+b64(signature),expires_at:iat+90});
  }catch{return response(503,{status:'uncertain-hold'});}
}
