import assert from 'node:assert/strict';import test from 'node:test';
import { generateKeyPairSync,createHash } from 'node:crypto';
import { issueApprovedSource,boundedInput } from './source-authorizer.mjs';
import { verifySourceAuthorization } from './source-authorization.mjs';
const now=Math.floor(Date.now()/1000),job='a'.repeat(32),authorization='b'.repeat(32),instance='c'.repeat(32),digest=createHash('sha256').update('fixture only').digest('hex');
const keys=generateKeyPairSync('ed25519'),other=generateKeyPairSync('ed25519');
function fixture(){
 const env={VAULT_SOURCE_AUTHORIZER_ENABLED:'1',VAULT_SOURCE_AUTHORIZATION_ID:authorization,VAULT_SOURCE_AUTHORIZATION_JOB_ID:job,
 VAULT_SOURCE_AUTHORIZATION_SHA256:digest,VAULT_SOURCE_AUTHORIZATION_SIZE_BYTES:'12',VAULT_SOURCE_AUTHORIZATION_NOT_AFTER:String(now+240),
 VAULT_PRODUCER_INSTANCE:instance,VAULT_PRODUCER_ID:'fixture-operator',VAULT_SOURCE_AUTHORIZATION_KID:'fixture-source-key',
 VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY:keys.publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('hex'),
 VAULT_SOURCE_AUTHORIZATION_PRIVATE_PKCS8_HEX:keys.privateKey.export({type:'pkcs8',format:'der'}).toString('hex')};
 const input={authorization_id:authorization,job_id:job,source_sha256:digest,size_bytes:12},used=new Set();
 const state={consume:async(id,j)=>{if(used.has(id)||used.has(j))return false;used.add(id);used.add(j);return true;}};
 const request=(inputOverride=input,headers={})=>new Request('https://vault-source-authorizer.internal/v1/issue-approved-source',{method:'POST',headers:{'content-type':'application/json',...headers},body:JSON.stringify(inputOverride)});
 return {env,input,state,used,request};
}
test('separately configured immutable authorization issues one exact producer-compatible signature',async()=>{
 const f=fixture();const result=await issueApprovedSource(f.input,f.env,f.state,()=>now);assert.equal(result.status,201);const permit=await result.json();
 assert.equal(permit.expires_at,now+90);assert.equal(await verifySourceAuthorization(permit.permit,f.env,{jobId:job,expected:digest,length:12},now),true);
 assert.equal((await issueApprovedSource(f.input,f.env,f.state,()=>now)).status,403);assert.equal(f.used.size,2);
 assert.equal(await verifySourceAuthorization(permit.permit,f.env,{jobId:'d'.repeat(32),expected:digest,length:12},now),false);
});
test('caller cannot choose arbitrary id, digest, size, extra fields, or invalid/missing private pin',async()=>{
 for(const change of [{authorization_id:'e'.repeat(32)},{job_id:'f'.repeat(32)},{source_sha256:'0'.repeat(64)},{size_bytes:1},{unexpected:true}]){
 const f=fixture();assert.equal((await issueApprovedSource({...f.input,...change},f.env,f.state,()=>now)).status,403);assert.equal(f.used.size,0);}
 for(const [key,value] of [['VAULT_SOURCE_AUTHORIZER_ENABLED','0'],['VAULT_SOURCE_AUTHORIZATION_NOT_AFTER',String(now+89)],['VAULT_SOURCE_AUTHORIZATION_PRIVATE_PKCS8_HEX',other.privateKey.export({type:'pkcs8',format:'der'}).toString('hex')]]){
 const f=fixture();f.env[key]=value;assert.equal((await issueApprovedSource(f.input,f.env,f.state,()=>now)).status,403);assert.equal(f.used.size,0);}
});
test('strict request boundary denies bearer, browser, extra keys, oversized body, wrong URL and disabled role',async()=>{
 const f=fixture();assert.deepEqual(await boundedInput(f.request(),f.env,now),f.input);
 for(const headers of [{authorization:'Bearer test'},{cookie:'x=y'},{origin:'https://invalid.example'},{'cf-access-jwt-assertion':'test'},{'content-type':'text/plain'}])assert.equal(await boundedInput(f.request(f.input,headers),f.env,now),null);
 assert.equal(await boundedInput(f.request({...f.input,extra:'x'.repeat(1000)}),f.env,now),null);
 assert.equal(await boundedInput(new Request('https://wrong.invalid/v1/issue-approved-source',{method:'POST',body:JSON.stringify(f.input)}),f.env,now),null);
});
test('actual named entrypoint and storage adapter route exactly one configured approval, no replay across changed authorization',async()=>{
 const {register}=await import('node:module');
 const shim='data:text/javascript,'+encodeURIComponent('export class WorkerEntrypoint { constructor(ctx,env){this.ctx=ctx;this.env=env} } export class DurableObject extends WorkerEntrypoint {}');
 register('data:text/javascript,'+encodeURIComponent(`export function resolve(s,c,next){if(s==='cloudflare:workers')return {url:${JSON.stringify(shim)},shortCircuit:true};return next(s,c)}`),import.meta.url);
 const {default:entry,VaultApprovedSourceAuthorization,VaultSourceAuthorizationState}=await import('./source-authorizer-worker.mjs');
 const f=fixture(),values=new Map();let queue=Promise.resolve(),routed=0;
 const state={id:'fixed-slot',storage:{transaction(fn){const result=queue.then(()=>fn({get:k=>values.get(k),put:(k,v)=>values.set(k,v)}));queue=result.catch(()=>{});return result;}}};
 const doInstance=new VaultSourceAuthorizationState(state,f.env);f.env.VAULT_SOURCE_AUTHORIZATION_STATE={idFromName:name=>{assert.equal(name,'vault-source-authorization-ledger-v1');return 'fixed-slot';},getByName:name=>{assert.equal(name,'vault-source-authorization-ledger-v1');routed++;return {fetch:r=>doInstance.fetch(r)};}};
 const named=new VaultApprovedSourceAuthorization({},f.env);
 assert.equal(entry.fetch().status,403);
 assert.equal((await named.fetch(f.request({...f.input,job_id:'d'.repeat(32)}))).status,403);assert.equal(routed,0);
 const rs=await Promise.all([named.fetch(f.request()),named.fetch(f.request())]);assert.deepEqual(rs.map(x=>x.status).sort(),[201,403]);assert.equal(values.size,2);
 const newAuthorization='f'.repeat(32);f.env.VAULT_SOURCE_AUTHORIZATION_ID=newAuthorization;
 f.env.VAULT_PRODUCER_INSTANCE='d'.repeat(32); // rotated producer identity cannot erase the ledger
 assert.equal((await named.fetch(f.request({...f.input,authorization_id:newAuthorization}))).status,403);
 assert.equal(values.size,2);
 const mismatch=new VaultSourceAuthorizationState({...state,id:'wrong'},f.env);assert.equal((await mismatch.fetch(f.request({...f.input,authorization_id:newAuthorization}))).status,403);
});
