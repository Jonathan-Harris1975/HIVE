import assert from 'node:assert/strict';import test from 'node:test';import { createHash,createHmac,generateKeyPairSync,sign,verify,timingSafeEqual } from 'node:crypto';
import { approvedJob, sealApprovedSource } from './private-producer.mjs';
import writer, { INSERT_SQL, READ_SQL } from './worker.mjs';
import {mkdtempSync,readFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {spawnSync} from 'node:child_process';
Object.defineProperty(crypto.subtle,'timingSafeEqual',{value:timingSafeEqual});
const JOB='a'.repeat(32), INSTANCE='b'.repeat(32), SEAL_SHA='c'.repeat(64), producer='fixture-operator', clear=Buffer.from('fixture only');
const sha=b=>createHash('sha256').update(b).digest('hex');const json=v=>JSON.stringify(v,Object.keys(v).sort());const hmac=(key,s)=>createHmac('sha256',Buffer.from(key,'hex')).update(s).digest('hex');const b64=v=>Buffer.from(v).toString('base64url');
const now=Math.floor(Date.now()/1000);const {privateKey,publicKey}=generateKeyPairSync('ed25519');
const authorizationKeys=generateKeyPairSync('ed25519');const unauthorizedKeys=generateKeyPairSync('ed25519');
const authorizerKid='fixture-source-key';
function sourcePermit(body=clear,overrides={},key=authorizationKeys.privateKey,headerOverrides={}){
 const header={alg:'EdDSA',kid:authorizerKid,typ:'hive-vault-source-authorization+jwt',...headerOverrides};
 const claim={aud:'hive-vault-private-seal-producer',exp:now+90,iat:now,instance:INSTANCE,iss:'hive-vault-owner-source-authorizer',job_id:JOB,producer,purpose:'seal-approved-source',size_bytes:body.length,source_sha256:sha(body),...overrides};
 const unsigned=b64(json(header))+'.'+b64(json(claim));return unsigned+'.'+sign(null,Buffer.from(unsigned),key).toString('base64url');
}
const proof=(reqKey,hash,size,issued=now)=>hmac(reqKey,`hive-vault/private-seal/request/v1\n${json({instance:INSTANCE,producer,job_id:JOB,issued_at:issued,size_bytes:size})}\n${hash}`);
function receiptResp(status,record,headers={}){const raw=json(record);return new Response(raw,{status,headers:{'content-type':'application/json','cache-control':'no-store','content-length':String(Buffer.byteLength(raw)),...headers}})}
function fixtures(options={}){let reservation=null,calls=0,writes=0;const r={object_id:JOB,sha256:SEAL_SHA,size_bytes:40,status:'sealed_stored_restored'};const env={VAULT_PRIVATE_SEAL_PRODUCER_ENABLED:'1',VAULT_PRODUCER_PROVENANCE_ENABLED:'1',VAULT_PRODUCER_INSTANCE:INSTANCE,VAULT_PRODUCER_ID:producer,VAULT_PRODUCER_INPUT_TOKEN:'d'.repeat(43),VAULT_PRODUCER_CRYPTO_TOKEN:'e'.repeat(43),VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN:'f'.repeat(43),VAULT_PRODUCER_REQUEST_HMAC_HEX:'1'.repeat(64),VAULT_PRODUCER_RESPONSE_HMAC_HEX:'2'.repeat(64),VAULT_SOURCE_AUTHORIZATION_KID:authorizerKid,VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY:authorizationKeys.publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('hex')};
 const request=(changes={},body=clear)=>{const headers={'content-type':'application/octet-stream','content-length':String(body.length),authorization:'Bearer '+env.VAULT_PRODUCER_INPUT_TOKEN,'x-vault-approved-job-id':JOB,'x-vault-approved-source-sha256':sha(body),'x-vault-source-authorization':sourcePermit(body),...changes};return new Request('https://hive-vault-producer.internal/v1/seal-approved-source',{method:'POST',headers,body})};
 const adm={reserve:async id=>{assert.equal(id,JOB);if(reservation)return false;reservation='held';return true;},confirm:async id=>{assert.equal(id,JOB);if(reservation!=='held')return false;reservation='verified';return true;}};
 env.VAULT_CRYPTO_VPC={fetch:async req=>{calls++;assert.equal(req.url,'http://hive-vault-crypto.hive-vault.internal:8000/v1/seal-and-store');assert.equal(req.redirect,'manual');assert.equal(req.headers.get('authorization'),'Bearer '+env.VAULT_PRODUCER_CRYPTO_TOKEN);assert.equal(req.headers.get('x-vault-producer'),producer);assert.equal(req.headers.get('x-vault-job-id'),JOB);const issued=Number(req.headers.get('x-vault-issued-at'));assert.ok(Number.isSafeInteger(issued)&&issued>=now&&issued<=Math.floor(Date.now()/1000));assert.deepEqual(Buffer.from(await req.arrayBuffer()),clear);const requestProof=proof(env.VAULT_PRODUCER_REQUEST_HMAC_HEX,sha(clear),clear.length,issued);assert.equal(req.headers.get('x-vault-proof'),requestProof);if(options.cryptoFail)throw Error('fixture network failure');
 const raw=json(r);const native=hmac(env.VAULT_PRODUCER_RESPONSE_HMAC_HEX,`hive-vault/private-seal/response/v1\n${JOB}\n${requestProof}\n${raw}`);const payload={...r,aud:'hive-vault-verified-provenance',exp:issued+90,iat:issued,instance:INSTANCE,iss:'hive-vault-private-crypto',producer};const signed=b64(json({alg:'EdDSA',kid:'fixture-key',typ:'hive-vault-provenance+jwt'}))+'.'+b64(json(payload));const token=signed+'.'+sign(null,Buffer.from(signed),privateKey).toString('base64url');return receiptResp(201,r,{'x-vault-receipt-proof':options.badProof?'0'.repeat(64):native,'x-vault-provenance-proof':token});}};
 env.VAULT_PRODUCER_PROVENANCE_WRITER={fetch:async req=>{writes++;assert.equal(req.url,'https://hive-vault-provenance-writer.internal/v1/record-verified-ciphertext');assert.equal(req.headers.get('authorization'),'Bearer '+env.VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN);const data=await req.json();assert.deepEqual(Object.keys(data),['attestation']);const [head,body,sig]=data.attestation.split('.');assert.ok(verify(null,Buffer.from(head+'.'+body),publicKey,Buffer.from(sig,'base64url')));const claim=JSON.parse(Buffer.from(body,'base64url'));assert.equal(claim.object_id,JOB);assert.equal(claim.instance,INSTANCE);if(options.writerFail)throw Error('lost writer response');if(options.writerEnv){const out=await writer.fetch(new Request(req.url,{method:'POST',headers:req.headers,body:json(data)}),options.writerEnv);return out;}return receiptResp(201,{object_id:JOB,instance:INSTANCE,sha256:SEAL_SHA,size_bytes:40,status:'verified'});}};
 return {env,request,adm,run:(req=request())=>sealApprovedSource(req,env,adm,()=>now),state:()=>({reservation,calls,writes})};}
test('exact authenticated bytes -> private crypto -> independently verified writer -> metadata receipt only; no replay',async()=>{const f=fixtures();assert.equal(await approvedJob(f.request(),f.env,now),JOB);const response=await f.run();assert.equal(response.status,201);assert.deepEqual(await response.json(),{object_id:JOB,instance:INSTANCE,sha256:SEAL_SHA,size_bytes:40,status:'verified'});assert.equal((await f.run()).status,409);assert.deepEqual(f.state(),{reservation:'verified',calls:1,writes:1});});
test('disabled, wrong auth, wrong source digest, invalid length, browser and arbitrary path denied before reservation',async()=>{for(const variant of ['disabled','duplicate-token','auth','digest','length','cookie','origin','path','encoding']){const f=fixtures();let req=f.request();switch(variant){case 'disabled':f.env.VAULT_PRIVATE_SEAL_PRODUCER_ENABLED='0';break;case 'duplicate-token':f.env.VAULT_PRODUCER_INPUT_TOKEN=f.env.VAULT_PRODUCER_CRYPTO_TOKEN;break;case 'auth':req=f.request({authorization:'Bearer '+'z'.repeat(43)});break;case 'digest':req=f.request({'x-vault-approved-source-sha256':'0'.repeat(64)});break;case 'length':req=f.request({'content-length':'9999999'});break;case 'cookie':req=f.request({cookie:'a=b'});break;case 'origin':req=f.request({origin:'https://fixture.invalid'});break;case 'path':req=new Request('https://hive-vault-producer.internal/other',{method:'POST',body:clear});break;case 'encoding':req=f.request({'content-encoding':'gzip'});break;}const status=(await f.run(req)).status;assert.ok(status===403||status===503,variant);assert.deepEqual(f.state(),{reservation:null,calls:0,writes:0},variant);}});
test('ambiguous crypto or writer result, invalid HMAC and concurrent calls cannot resubmit',async()=>{for(const [opts,writes] of [[{cryptoFail:true},0],[{badProof:true},0],[{writerFail:true},1]]){const f=fixtures(opts);assert.equal((await f.run()).status,503);assert.equal((await f.run()).status,409);assert.deepEqual(f.state(),{reservation:'held',calls:1,writes});}const f=fixtures();const results=await Promise.all([f.run(),f.run()]);assert.deepEqual(results.map(x=>x.status).sort(),[201,409]);assert.deepEqual(f.state(),{reservation:'verified',calls:1,writes:1});});

test('actual verified-provenance Worker and SQLite schema receive independent signed record; exact readback and no duplicate',async t=>{
  const directory=mkdtempSync(join(tmpdir(),'vault-private-producer-fixture-')); t.after(()=>rmSync(directory,{recursive:true,force:true})); const path=join(directory,'fixture.sqlite');
  function db(query){const cmd=spawnSync('python3',['-B','-c',`import json,sqlite3,sys
q=json.load(sys.stdin)
with sqlite3.connect(sys.argv[1]) as conn:
 conn.row_factory=sqlite3.Row
 if "schema" in q:
  conn.executescript(q["schema"])
  rows=[]
 else: rows=[dict(r) for r in conn.execute(q["stmt"],q["args"]).fetchall()]
 print(json.dumps(rows))`,path],{input:JSON.stringify(query),encoding:'utf8',timeout:4000});assert.equal(cmd.status,0,'fixture SQLite error');return JSON.parse(cmd.stdout);}
  db({schema:readFileSync(new URL('0001_verified_provenance.sql',import.meta.url),'utf8')});
  const writerEnv={VAULT_PROVENANCE_ENABLED:'1',VAULT_PROVENANCE_PRIVATE_WRITER_ENABLED:'1',VAULT_PROVENANCE_PRIVATE_READER_ENABLED:'1',VAULT_PROVENANCE_INSTANCE:INSTANCE,VAULT_PROVENANCE_PRODUCER:producer,VAULT_PROVENANCE_SIGNER_KID:'fixture-key',VAULT_PROVENANCE_PUBLIC_KEY:publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('hex'),VAULT_PROVENANCE_READER_TOKEN:'R'.repeat(43),VAULT_PROVENANCE_WRITER_TOKEN:'f'.repeat(43),VAULT_PROVENANCE_READ_HOST:'hive-vault-provenance.example.invalid',VAULT_VERIFIED_PROVENANCE:{prepare(stmt){assert.ok(stmt===INSERT_SQL||stmt===READ_SQL);return {bind(...args){return {async all(){return {success:true,results:db({stmt,args})}}}}}}}};
  const f=fixtures({writerEnv});const result=await f.run();assert.equal(result.status,201);assert.deepEqual(await result.json(),{instance:INSTANCE,object_id:JOB,sha256:SEAL_SHA,size_bytes:40,status:'verified'});assert.equal((await f.run()).status,409);const rows=db({stmt:'SELECT COUNT(*) AS n FROM hive_vault_verified_provenance',args:[]});assert.equal(rows[0].n,1);assert.equal(f.state().writes,1);
});

test('actual named Worker and job DO entrypoints deny default and mismatched slot; same job only one provider call',async()=>{
  const {register}=await import('node:module');
  const shim='data:text/javascript,'+encodeURIComponent('export class WorkerEntrypoint { constructor(ctx,env){this.ctx=ctx;this.env=env} } export class DurableObject extends WorkerEntrypoint {}');
  register('data:text/javascript,'+encodeURIComponent(`export function resolve(s,c,next){if(s==='cloudflare:workers')return {url:${JSON.stringify(shim)},shortCircuit:true};return next(s,c)}`),import.meta.url);
  const {default: entry,VaultPrivateSealProducer,VaultProducerJobState}=await import('./private-producer-worker.mjs');
  const f=fixtures(); const values=new Map();const tx={get:async key=>values.get(key),put:async(key,value)=>values.set(key,value)}; const ctx={id:'fixture:'+JOB,storage:{transaction:fn=>fn(tx)}};
  let routed=0;const realDO=new VaultProducerJobState(ctx,f.env); f.env.VAULT_PRODUCER_JOB_STATE={idFromName:name=>{assert.equal(name,INSTANCE+':'+JOB);return 'fixture:'+JOB;},getByName:name=>{routed++;assert.equal(name,INSTANCE+':'+JOB);return {fetch:req=>realDO.fetch(req)}}};
  assert.equal(entry.fetch(f.request()).status,403);const named=new VaultPrivateSealProducer({},f.env);
  for(const headers of [
    {'x-vault-approved-job-id':'f'.repeat(32),'x-vault-source-authorization':sourcePermit(clear,{},unauthorizedKeys.privateKey)},
    {'x-vault-approved-job-id':'f'.repeat(32)},
    {'x-vault-source-authorization':sourcePermit(clear,{iat:now-100,exp:now-10})},
    {'x-vault-source-authorization':'malformed'},
    {'x-vault-approved-source-sha256':'0'.repeat(64)},
  ]){assert.equal((await named.fetch(f.request(headers))).status,403);}
  assert.equal(routed,0);assert.equal(values.size,0);
  assert.equal((await named.fetch(f.request())).status,201);assert.equal((await named.fetch(f.request())).status,409);assert.equal(routed,2);const misrouted=new VaultProducerJobState({id:'wrong',storage:{transaction:()=>{throw Error('wrong slot must not transact')}}},f.env);assert.equal((await misrouted.fetch(f.request())).status,403);assert.equal(f.state().calls,1);assert.equal(f.state().writes,1);assert.deepEqual(values.get('reservation'),{job:JOB,state:'verified'});
});


test('input bearer cannot mint new job or authorize replacement source: independent signer, exact claims and expiry before any reservation',async()=>{
 const badClaims=[{job_id:'e'.repeat(32)},{source_sha256:'f'.repeat(64)},{size_bytes:clear.length+1},{instance:'e'.repeat(32)},{producer:'other-producer'},{iss:'other-authorizer'},{aud:'other-audience'},{purpose:'export'},{iat:now+10,exp:now+100},{iat:now-100,exp:now-10},{exp:now+91}];
 for(const change of badClaims){const f=fixtures();const req=f.request({'x-vault-source-authorization':sourcePermit(clear,change)});assert.equal((await f.run(req)).status,403,JSON.stringify(change));assert.deepEqual(f.state(),{reservation:null,calls:0,writes:0});}
 for(const token of ['',sourcePermit(clear,{},unauthorizedKeys.privateKey),sourcePermit(clear,{},authorizationKeys.privateKey,{kid:'wrong-source-key'}),sourcePermit(clear,{},authorizationKeys.privateKey,{typ:'wrong-type'}),'a.b.c']){const f=fixtures();assert.equal((await f.run(f.request({'x-vault-source-authorization':token}))).status,403);assert.deepEqual(f.state(),{reservation:null,calls:0,writes:0});}
 const f=fixtures();const forged=f.request({'x-vault-approved-job-id':'f'.repeat(32),'x-vault-source-authorization':sourcePermit(clear)});assert.equal((await f.run(forged)).status,403);assert.deepEqual(f.state(),{reservation:null,calls:0,writes:0});
 const replacement=Buffer.from('replacement');const req=f.request({'x-vault-source-authorization':sourcePermit(clear)},replacement);assert.equal((await f.run(req)).status,403);assert.deepEqual(f.state(),{reservation:null,calls:0,writes:0});
 const disabled=fixtures();delete disabled.env.VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY;assert.equal((await disabled.run()).status,403);assert.deepEqual(disabled.state(),{reservation:null,calls:0,writes:0});
});

test('permit must remain current immediately before provider dispatch; expired held job is never replayed',async()=>{
 const f=fixtures();const ticks=[now,now,now,now+90];const status=await sealApprovedSource(f.request(),f.env,f.adm,()=>ticks.shift()??now+90);assert.equal(status.status,503);assert.deepEqual(f.state(),{reservation:'held',calls:0,writes:0});
 assert.equal((await f.run()).status,409);assert.deepEqual(f.state(),{reservation:'held',calls:0,writes:0});
});
