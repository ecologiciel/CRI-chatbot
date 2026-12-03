/* Synthetic late responses for dashboard, analytics and review queries. */
const assert=require("node:assert/strict");
const http=require("node:http");
const path=require("node:path");
const {test}=require("node:test");
const esbuild=require("esbuild");
const {chromium}=require("playwright");
const entry=`
import React,{useState} from 'react';
import {createRoot} from 'react-dom/client';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {useDashboardStats} from './src/hooks/use-dashboard';
import {useAnalyticsOverview,useAnalyticsTimeSeries,useAnalyticsLanguages,useAnalyticsQuestionTypes,useAnalyticsTopQuestions} from './src/hooks/use-analytics';
import {useFeedbackStats,useUnansweredQuestions} from './src/hooks/use-feedback';
import {useLearningQuestions,useLearningQuestion,useLearningStats} from './src/hooks/use-learning';
import {useNotificationHistory,useNotificationStats,useNotificationTemplates} from './src/hooks/use-notifications';
import {useRAGEvaluationCases,useRAGEvaluationRuns} from './src/hooks/use-rag-evaluations';
import {useWhitelistEntries} from './src/hooks/use-whitelist';
window.fixture={tenant:'A',release:[],calls:[]};
const client=new QueryClient({defaultOptions:{queries:{retry:false}}});window.fixture.client=client;
function Page(){const [tenant,setTenant]=useState('A');
 const values=[useDashboardStats(),useAnalyticsOverview('30d'),useAnalyticsTimeSeries('30d'),useAnalyticsLanguages('30d'),useAnalyticsQuestionTypes('30d'),useAnalyticsTopQuestions('30d'),
 useFeedbackStats(),useUnansweredQuestions(),useLearningQuestions(),useLearningQuestion('same'),useLearningStats(),
 useNotificationHistory(),useNotificationStats(),useNotificationTemplates(),useRAGEvaluationCases(),useRAGEvaluationRuns(),useWhitelistEntries()];
 return <><button onClick={()=>{window.fixture.tenant='B';setTenant('B')}}>Switch</button><p id="tenant">{tenant}</p><output id="data">{JSON.stringify(values.map(q=>q.data?.marker||'loading'))}</output></>}
createRoot(document.getElementById('root')).render(<QueryClientProvider client={client}><Page/></QueryClientProvider>);
`;
const mock=`
export function useApiClient(){return {getTenantId:()=>window.fixture.tenant,get:async(path)=>{
 const tenant=window.fixture.tenant;window.fixture.calls.push({path,tenant});
 if(tenant==='A')await new Promise(resolve=>window.fixture.release.push(resolve));
 return {marker:'result-'+tenant};
}}}
`;
test("reporting and review queries reject late responses from a prior tenant",async()=>{
 const root=path.join(__dirname,"..");
 const built=await esbuild.build({stdin:{contents:entry,resolveDir:root,loader:"tsx"},bundle:true,write:false,platform:"browser",jsx:"automatic",nodePaths:process.env.NODE_PATH?[process.env.NODE_PATH]:[],plugins:[{name:"fixture",setup(build){
  build.onResolve({filter:/^@\/hooks\/use-auth$/},()=>({path:"auth",namespace:"fixture"}));
  build.onResolve({filter:/^@\/lib\/api\/(analytics|notifications)$/},args=>({path:path.join(root,"src",args.path.slice(2))+".ts"}));
  build.onLoad({filter:/.*/,namespace:"fixture"},()=>({contents:mock,loader:"tsx"}));
 }}]});
 const js=built.outputFiles[0].text.replaceAll("</script","<\\/script");
 const server=http.createServer((_req,res)=>{res.writeHead(200,{"Content-Type":"text/html"});res.end(`<div id="root"></div><script>${js}</script>`)});
 await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH&&{executablePath:process.env.CHROME_PATH})});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.waitForFunction(()=>window.fixture.release.length===17);
  await page.getByRole("button",{name:"Switch"}).click();await page.getByText("B",{exact:true}).waitFor();
  await page.evaluate(()=>window.fixture.release.forEach(resolve=>resolve()));
  if(process.env.EXPECT_BASELINE_LEAK==="1"){
   await page.waitForFunction(()=>document.querySelector('#data').textContent.includes('result-A'));
   assert.equal(await page.locator("#tenant").innerText(),"B");return;
  }
  await page.waitForFunction(()=>JSON.parse(document.querySelector('#data').textContent).every(x=>x==='result-B'));
  assert.deepEqual(JSON.parse(await page.locator("#data").innerText()),Array(17).fill("result-B"));
  await page.evaluate(()=>window.fixture.client.invalidateQueries({queryKey:["notifications","templates"]}));
  await page.waitForFunction(()=>window.fixture.calls.filter(x=>x.path==="/notifications/templates"&&x.tenant==="B").length>=2);
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve))}
});
