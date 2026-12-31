// Operator-only producer. No public URL, browser token, generic proxy or file persistence.
import { persistVerifiedReceipt } from './producer-binding.mjs';
import { sourceAuthorizationConfigured, verifySourceAuthorization } from './source-authorization.mjs';

const ID = /^[0-9a-f]{32}$/;
const HEX = /^[0-9a-f]{64}$/;
const TOKEN = /^[A-Za-z0-9_-]{43,86}$/;
const PRODUCER = /^[a-z][a-z0-9-]{1,39}$/;
const MAX_INPUT = 8 * 1024 * 1024;
const INPUT_URL = 'https://hive-vault-producer.internal/v1/seal-approved-source';
const CRYPTO_URL = 'http://hive-vault-crypto.hive-vault.internal:8000/v1/seal-and-store';
const enc = new TextEncoder();
const valid = (re, value) => typeof value === 'string' && re.test(value);
const canonical = value => JSON.stringify(value, Object.keys(value).sort());
const hex = bytes => [...new Uint8Array(bytes)].map(x => x.toString(16).padStart(2,'0')).join('');
const fromHex = value => Uint8Array.from(value.match(/../g), pair => Number.parseInt(pair,16));
const response = (status, value) => Response.json(value,{status,headers:{'cache-control':'no-store','x-content-type-options':'nosniff'}});
const unavailable = () => response(503,{status:'unverified-hold'});
const deny = () => response(403,{status:'denied'});

function equal(left,right) {
  if (typeof left !== 'string' || typeof right !== 'string' || left.length !== right.length) return false;
  let diff=0;for (let i=0;i<left.length;i++)diff|=left.charCodeAt(i)^right.charCodeAt(i);
  return diff===0;
}
function configured(env) {
  if (env?.VAULT_PRIVATE_SEAL_PRODUCER_ENABLED !== '1' || env?.VAULT_PRODUCER_PROVENANCE_ENABLED !== '1'
    || !valid(ID,env.VAULT_PRODUCER_INSTANCE) || !valid(PRODUCER,env.VAULT_PRODUCER_ID) || !sourceAuthorizationConfigured(env)
    || !valid(TOKEN,env.VAULT_PRODUCER_INPUT_TOKEN) || !valid(TOKEN,env.VAULT_PRODUCER_CRYPTO_TOKEN)
    || !valid(TOKEN,env.VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN)
    || !valid(HEX,env.VAULT_PRODUCER_REQUEST_HMAC_HEX) || !valid(HEX,env.VAULT_PRODUCER_RESPONSE_HMAC_HEX)
    || typeof env.VAULT_CRYPTO_VPC?.fetch !== 'function' || typeof env.VAULT_PRODUCER_PROVENANCE_WRITER?.fetch !== 'function') return false;
  return new Set([env.VAULT_PRODUCER_INPUT_TOKEN,env.VAULT_PRODUCER_CRYPTO_TOKEN,env.VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN,
    env.VAULT_PRODUCER_REQUEST_HMAC_HEX,env.VAULT_PRODUCER_RESPONSE_HMAC_HEX]).size===5;
}
function inputMetadata(request,env) {
  if (!configured(env) || request.url!==INPUT_URL || request.method!=='POST'
    || request.headers.has('cookie') || request.headers.has('origin') || request.headers.has('content-encoding')
    || request.headers.has('transfer-encoding') || request.headers.has('cf-access-jwt-assertion')
    || !equal(request.headers.get('authorization'),'Bearer '+env.VAULT_PRODUCER_INPUT_TOKEN)
    || request.headers.get('content-type')!=='application/octet-stream') return null;
  const jobId=request.headers.get('x-vault-approved-job-id'), expected=request.headers.get('x-vault-approved-source-sha256');
  const length=request.headers.get('content-length'),authorization=request.headers.get('x-vault-source-authorization');
  if(!valid(ID,jobId)||!valid(HEX,expected)||!valid(/^[1-9][0-9]{0,6}$/,length)||Number(length)>MAX_INPUT||!request.body||typeof authorization!=='string'||authorization.length>2500)return null;
  return {jobId,expected,length:Number(length),authorization};
}
async function bodyBytes(request,length) {
  const data=new Uint8Array(length);const reader=request.body.getReader();let at=0,timer;
  try {
    const deadline=new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('bounded input')),5000)});
    for (;;) {const next=await Promise.race([reader.read(),deadline]);if(next.done)break;
      if(!(next.value instanceof Uint8Array)||next.value.byteLength>length-at)throw Error('length');
      data.set(next.value,at);at+=next.value.byteLength;
    }
    if(at!==length)throw Error('length');return data;
  } catch(error) {data.fill(0);throw error;} finally {clearTimeout(timer);try{void reader.cancel().catch(()=>{});}catch{}reader.releaseLock();}
}
async function requestProof(env,jobId,issuedAt,clearHash,length) {
  const key=await crypto.subtle.importKey('raw',fromHex(env.VAULT_PRODUCER_REQUEST_HMAC_HEX),{name:'HMAC',hash:'SHA-256'},false,['sign']);
  const meta=canonical({instance:env.VAULT_PRODUCER_INSTANCE,producer:env.VAULT_PRODUCER_ID,job_id:jobId,issued_at:issuedAt,size_bytes:length});
  return hex(await crypto.subtle.sign('HMAC',key,enc.encode(`hive-vault/private-seal/request/v1\n${meta}\n${clearHash}`)));
}

// Reserve in a dedicated SQLite Durable Object BEFORE any crypto call. A
// reservation is terminal after uncertainty or completion. No raw bytes or
// input digest are stored. The caller cannot read, reset, or rearm this slot.
export async function sealApprovedSource(request,env,admission,now=()=>Math.floor(Date.now()/1000)) {
  const meta=inputMetadata(request,env);if(!meta)return deny();
  if(!admission||typeof admission.reserve!=='function'||typeof admission.confirm!=='function')return unavailable();
  let clear;try {
    if(!await verifySourceAuthorization(meta.authorization,env,meta,now()))return deny();
    clear=await bodyBytes(request,meta.length);
    const clearHash=hex(await crypto.subtle.digest('SHA-256',clear));
    if(!equal(clearHash,meta.expected)||request.signal.aborted)return deny();
    const issuedAt=now();if(!Number.isSafeInteger(issuedAt)||issuedAt<=0)return unavailable();
    const proof=await requestProof(env,meta.jobId,issuedAt,clearHash,meta.length);
    if(request.signal.aborted||!await verifySourceAuthorization(meta.authorization,env,meta,now()))return deny();
    if(!await admission.reserve(meta.jobId))return response(409,{status:'unverified-hold'});
    // No replay or fallback: a timeout may be ambiguous. Even if the backend
    // has no effects the exact reserved job remains held for operator review.
    if(request.signal.aborted||!await verifySourceAuthorization(meta.authorization,env,meta,now()))return unavailable();
    const result=await env.VAULT_CRYPTO_VPC.fetch(new Request(CRYPTO_URL,{
      method:'POST',redirect:'manual',signal:AbortSignal.any([request.signal,AbortSignal.timeout(45_000)]),
      headers:{'content-type':'application/octet-stream','content-length':String(meta.length),authorization:'Bearer '+env.VAULT_PRODUCER_CRYPTO_TOKEN,
        'x-vault-producer':env.VAULT_PRODUCER_ID,'x-vault-job-id':meta.jobId,'x-vault-issued-at':String(issuedAt),'x-vault-proof':proof},body:clear,
    }));
    const verified=await persistVerifiedReceipt(env,{jobId:meta.jobId,requestProof:proof,response:result});
    if(!await admission.confirm(meta.jobId))return unavailable();
    return response(201,verified);
  } catch {return unavailable();} finally {if(clear)clear.fill(0);}
}
// Authenticate the complete permit before even selecting a per-job object.
export async function approvedJob(request,env,now=Math.floor(Date.now()/1000)){
  const meta=inputMetadata(request,env);
  return meta&&!request.signal.aborted&&await verifySourceAuthorization(meta.authorization,env,meta,now)?meta.jobId:null;
}
