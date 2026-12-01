const assert = require('node:assert/strict');
const {test} = require('node:test');
const path = require('node:path');
const Module = require('node:module');
const esbuild = require('esbuild');

test('public route accepts provisionable slugs and remounts on institution changes', async()=>{
 const result=await esbuild.build({entryPoints:[path.join(__dirname,'../src/app/[tenantSlug]/page.tsx')],bundle:true,write:false,platform:'node',format:'cjs',jsx:'automatic',nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:'fixture',setup(build){
  build.onResolve({filter:/^(next\/navigation|@\/components\/public\/demo-chat)$/},args=>({path:args.path,namespace:'fixture'}));
  build.onLoad({filter:/.*/,namespace:'fixture'},args=>({contents:args.path==='next/navigation'?'export function notFound(){throw Error("not-found")}':'export function DemoChat(){}',loader:'tsx'}));
 }}]});
 const mod=new Module(path.join(__dirname,'fixture-route.cjs'),module); mod.filename=mod.id; mod.paths=module.paths;
 mod._compile(result.outputFiles[0].text,mod.filename); const render=mod.exports.default;
 const page=slug=>render({params:Promise.resolve({tenantSlug:slug})});
 for(const slug of ['onssa','a1','x'.repeat(50)]) {const element=await page(slug);assert.equal(element.key,slug);assert.equal(element.props.tenantSlug,slug)}
 for(const slug of ['admin','api','public','system','tenant','template','test','login','dashboard','sa','onssa-other','a','X1']) await assert.rejects(page(slug),/not-found/);
});
