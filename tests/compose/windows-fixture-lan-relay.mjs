/**
 * Optional Windows/Docker Desktop synthetic-fixture LAN relay, not production.
 * Use only if the desktop's published Web port works from 127.0.0.1 but
 * is unreachable using the actual host IP. Does not modify OS/firewall settings.
 * Usage: node tests/compose/windows-fixture-lan-relay.mjs <LAN IPv4> <public port> <Docker Web port>
 */
import net from "node:net";
import assert from "node:assert/strict";

const [bind, publicPortRaw, targetPortRaw]=process.argv.slice(2);
const publicPort=Number(publicPortRaw), targetPort=Number(targetPortRaw);
const privateIPv4=(ip)=>{
  if(net.isIP(ip)!==4) return false;
  const [a,b]=ip.split(".").map(Number);
  return a===10 || (a===172&&b>=16&&b<=31) || (a===192&&b===168);
};
assert(process.env.WORKSHOP_COMPOSE_FIXTURE==="1", "Explicit synthetic fixture opt-in required");
assert(privateIPv4(bind), "LAN bind must be private IPv4, not wildcard");
for(const port of [publicPort,targetPort]) assert(Number.isInteger(port)&&port>1024&&port<=65535,"Invalid port");
assert(publicPort!==targetPort,"Use separate public and Docker Web ports");
const target="http://127.0.0.1:"+targetPort;
const probe=await fetch(target+"/__workshop_health",{signal:AbortSignal.timeout(5000)});
assert.equal(probe.status,204,"Target is not the Workshop Web liveness endpoint");
const config=await fetch(target+"/runtime-config.js",{signal:AbortSignal.timeout(5000)});
assert.equal(config.status,200);
const runtime = await config.text();
assert.match(runtime,/fixtureMode:\s*true/u,"Only synthetic Workshop gateway may use this relay");
// Do not truncate a deliberately long Prompt Check while relaying the local
// synthetic Web. Use the verified public runtime setting, bounded to 1500 s.
const seconds = Number(runtime.match(/promptCheckTimeoutSeconds:\s*([0-9]+)(?:[, }])/u)?.[1] ?? 165);
assert(Number.isInteger(seconds) && seconds >= 1 && seconds <= 1500, "Invalid fixture frontend timeout");
const idleMs = Math.max(180000, (seconds + 15) * 1000);
const clients=new Set();
const server=net.createServer(client=>{
  if(clients.size>=32){client.destroy();return}
  const upstream=net.createConnection({host:"127.0.0.1",port:targetPort});
  clients.add(client);
  let closed=false;
  function close(){
    if(closed)return;closed=true;clients.delete(client);
    client.destroy();upstream.destroy();
  }
  client.pipe(upstream);upstream.pipe(client);
  client.on("error",close);upstream.on("error",close);
  client.on("close",close);upstream.on("close",close);
  client.setTimeout(idleMs,close);upstream.setTimeout(idleMs,close);
});
for(const signal of ["SIGINT","SIGTERM"])process.once(signal,()=>{for(const c of clients)c.destroy();server.close()});
server.on("error",error=>{console.error("Fixture relay failed:",error.code);process.exitCode=1});
server.listen({host:bind,port:publicPort,exclusive:true},()=>console.log("Synthetic Workshop only at http://"+bind+":"+publicPort+" (this does not change Windows Firewall). Ctrl+C to stop."));
