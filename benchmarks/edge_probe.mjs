export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname !== "/check" || request.method !== "GET" ||
        Date.now() > Number(env.EXPIRES_MS)) return new Response(null,{status:404});
    const token=request.headers.get("x-probe-token");
    if (!token || !/^[a-f0-9]{64}$/.test(token)) return new Response(null,{status:404});
    const digest=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",new TextEncoder().encode(token))),v=>v.toString(16).padStart(2,"0")).join("");
    let d=0;
    for (let i=0;i<64;i++) d|=digest.charCodeAt(i)^env.PROBE_DIGEST.charCodeAt(i);
    if(d) return new Response(null,{status:404});
    const samples=[];
    for (let i=0;i<5;i++) {
      const start=performance.now();
      const upstream=await fetch("https://api.blablalink.com/",{method:"GET",cache:"no-store",redirect:"manual",signal:AbortSignal.timeout(4000)});
      const got=performance.now()-start;
      await upstream.body?.cancel();
      samples.push({status:upstream.status,ms:got});
      if(upstream.status===429 || upstream.status>=500) break;
      if(i<4) await new Promise(r=>setTimeout(r,300));
    }
    return Response.json({ingress:request.cf?.colo??null,samples},{headers:{"cache-control":"no-store"}});
  },
};

