import React,{useEffect,useState} from 'react';
import {createRoot} from 'react-dom/client';
import {ArrowLeft,ArrowRight,ArrowUpRight,Check,CheckCircle,Clock,Command,Eye,FlowArrow,ListChecks,Monitor,Pause,Play,Plus,Minus,RadioButton,SidebarSimple,WarningCircle,WifiHigh,WifiSlash,X} from '@phosphor-icons/react';
import {read} from './api';
import type {Run,RunSummary,Step,Decision,Event,Bounds} from './types';
import './style.css';

const statuses:Record<string,string>={running:'进行中',completed:'已完成',stopped:'已停止',interrupted:'已中止',error:'异常',dry_run:'预演',unconfirmed:'状态未确认'};
const phases:Record<string,string>={planner:'规划',locator:'定位',guard:'审查',final_guard:'最终复核'};
const outcomes:Record<string,string>={observed:'效果已确认',unexpected:'出现非预期页面',no_effect:'未观察到预期效果',none:'没有待核验动作'};
const usesSingleDecision=(mode:string)=>['react','workflow','hybrid'].includes(mode);
const actions:Record<string,string>={tap:'点击',swipe:'滑动',back:'返回',wait:'等待',finish:'完成',stop:'停止'};
function time(value:string|undefined){return value?new Date(value).toLocaleTimeString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'}):'—'}
function date(value:string){return new Date(value).toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit',timeZone:'Asia/Shanghai'})}
function duration(value:number|null){if(value==null)return '—';return `${Math.floor(value/60)}分${Math.round(value%60)}秒`}

function useCatalog(){
  const [runs,setRuns]=useState<RunSummary[]>([]),[error,setError]=useState(''),[online,setOnline]=useState(false),[ready,setReady]=useState(false);
  useEffect(()=>{const abort=new AbortController();read<{runs:RunSummary[]}>('/api/runs',abort.signal).then(v=>{setRuns(v.runs);setReady(true)}).catch(e=>{if(e.name!=='AbortError'){setError(e.message);setReady(true)}});
    const stream=new EventSource('/api/runs/events');
    const listener=(event:MessageEvent)=>{try{setRuns(JSON.parse(event.data).runs);setOnline(true);setError('');setReady(true)}catch{setError('收到的运行记录无法解析')}};
    stream.addEventListener('catalog',listener as EventListener);stream.onopen=()=>setOnline(true);stream.onerror=()=>setOnline(false);
    return()=>{abort.abort();stream.close()};},[]);
  return {runs,error,online,ready};
}
function useRun(id:string){
  const [run,setRun]=useState<Run|null>(null),[error,setError]=useState('');
  useEffect(()=>{setRun(null);setError('');if(!id)return;const abort=new AbortController();
    read<Run>(`/api/runs/${id}`,abort.signal).then(setRun).catch(e=>{if(e.name!=='AbortError')setError(e.message)});
    const stream=new EventSource(`/api/runs/${id}/events`);
    const listener=(event:MessageEvent)=>{try{setRun(JSON.parse(event.data));setError('')}catch{setError('实时记录无法解析')}};
    stream.addEventListener('snapshot',listener as EventListener);
    return()=>{abort.abort();stream.close()};},[id]);
  return {run,error};
}
function Tag({status}:{status:string}){return <span className={`tag ${status}`}><span className="status-dot"/>{statuses[status]||status}</span>}
function Empty({title,detail}:{title:string;detail:string}){return <div className="empty"><Monitor size={34} weight="light"/><h2>{title}</h2><p>{detail}</p></div>}
function Overlay({step,width,height,visible}:{step:Step;width:number;height:number;visible:boolean}){
  if(!visible||!width)return null;
  const decision=step.decision,bounds=decision?.target_bounds;
  const review=step.target_reviews.at(-1)?.target_location.candidates[0]?.bounds;
  const box=(b:Bounds,kind:string)=><rect className={kind} x={b.left} y={b.top} width={b.right-b.left} height={b.bottom-b.top} rx="7"/>;
  const point=decision?.move.action==='tap'?decision.move.args:null;
  return <svg className="overlay" viewBox={`0 0 ${width} ${height}`} aria-label="目标框与点击落点">{bounds&&box(bounds,'proposed-box')}{review&&box(review,'review-box')}{point&&<g className="tap-point"><circle cx={point.x} cy={point.y} r={Math.max(width/130,10)}/><path d={`M${point.x-35},${point.y}h70 M${point.x},${point.y-35}v70`}/></g>}</svg>;
}
function Screen({run,step}:{run:Run;step:Step}){
  const [show,setShow]=useState(true),[zoom,setZoom]=useState(1),[size,setSize]=useState({width:0,height:0}),[failed,setFailed]=useState(false);
  const filename=step.screenshots.at(-1)||run.screenshot;
  useEffect(()=>{setFailed(false);setZoom(1)},[run.id,step.number,filename]);
  return <section className="screen-panel"><div className="panel-heading"><div><Monitor size={17}/><h2>设备画面</h2><span className="eyebrow">STEP {String(step.number).padStart(2,'0')}</span></div><div className="screen-tools"><button className={show?'icon active':'icon'} title="显示目标与落点" aria-label="显示目标与落点" aria-pressed={show} onClick={()=>setShow(!show)}><Eye size={17}/></button><span className="tool-divider"/><button className="icon" aria-label="缩小" disabled={zoom===1} onClick={()=>setZoom(v=>Math.max(1,v-.5))}><Minus size={16}/></button><span className="zoom">{zoom*100}%</span><button className="icon" aria-label="放大" disabled={zoom===3} onClick={()=>setZoom(v=>Math.min(3,v+.5))}><Plus size={16}/></button></div></div>
    <div className="screen-scroll">{filename&&!failed?<div className="image-wrap" style={{width:`${zoom*100}%`}}><img alt={`步骤 ${step.number} 的设备截图`} src={`/api/runs/${run.id}/images/${filename}`} onLoad={e=>setSize({width:e.currentTarget.naturalWidth,height:e.currentTarget.naturalHeight})} onError={()=>setFailed(true)}/><Overlay step={step} {...size} visible={show}/></div>:<Empty title="还没有截图" detail={failed?'这张截图文件暂时无法读取':'执行器保存第一张截图后会显示在这里'}/>}</div>
    <div className="screen-caption"><div><span className="legend proposed"/>提案目标{!usesSingleDecision(run.planning_mode)&&<><span className="legend reviewed"/>独立定位</>}<span className="legend point"/>点击落点</div><span>{size.width?`${size.width} × ${size.height}`:'等待画面'}</span></div>
  </section>;
}
function Paragraph({label,children}:{label:string;children:React.ReactNode}){return <div className="explanation"><h3>{label}</h3><div>{children||<span className="muted">尚未记录</span>}</div></div>}
function Notes({step,run}:{step:Step;run:Run}){
  const [tab,setTab]=useState('reason');const d=step.decision||step.intent;
  const cost=d?.cost;const target=step.grounding?.target;
  const local=step.proposal_source==='workflow', single=usesSingleDecision(run.planning_mode);
  return <section className="notes-panel"><div className="notes-tabs" role="tablist" aria-label="步骤详情">{[['reason','决策说明'],['review','执行检查'],['plan','任务计划']].map(([id,name])=><button role="tab" aria-selected={tab===id} className={tab===id?'selected':''} key={id} onClick={()=>setTab(id)}>{name}</button>)}</div>
    <div className="notes-content">{tab==='reason'?<>
      <div className="note-title"><Command size={20}/><span>{local?'本地流程决策':'模型决策说明'}</span><span className="tiny-label">{local&&step.workflow_node?step.workflow_node:`步骤 ${step.number}`}</span></div>
      <Paragraph label="观察到什么">{d?.observation}</Paragraph><Paragraph label="为什么这样做">{d?.reason}</Paragraph><Paragraph label="预期看到什么">{d?.expected_effect}</Paragraph>
      {step.effect&&<div className={`effect-box ${step.effect.outcome}`}><strong>{outcomes[step.effect.outcome]||step.effect.outcome}</strong><p>{step.effect.evidence}</p></div>}
      <p className="caption">{local?'这里展示流程节点的动作依据与可见证据。':'这里展示模型输出的简短说明与可见证据。'}</p>
    </>:tab==='review'?<>
      <div className="note-title"><Eye size={20}/><span>审查与定位证据</span></div>
      {single&&!step.guard?<Paragraph label="单步循环">{local?'本地流程按当前画面匹配节点，执行前复核控件，执行后核对预期界面。':'模型每轮提出一个动作，执行器检查后输入，再根据新画面判断效果。'}</Paragraph>:(single?[['独立核验',step.guard]]:[['独立审查',step.guard],['执行前复核',step.final_guard]]).map(([name,raw])=>{const v=raw as Step['guard'];return <div className="review-item" key={String(name)}><div><strong>{String(name)}</strong><span className={v?.allow?'verdict good':'verdict'}>{v?(v.allow?'允许候选':'拒绝候选'):'尚未记录'}</span></div><p>{v?.reason||'等待执行器的审查结果'}</p></div>})}
      <Paragraph label="位置核验">{step.target_reviews.length?step.target_reviews.map((v,i)=><p key={i} className={v.matched?'good-text':'bad-text'}>{v.matched?'位置一致':'位置不一致'} · {v.reason}</p>):local?'目标框和落点来自当前帧的本地识别，执行前重新检查控件。':single?'目标框和落点由本轮模型给出，执行器检查坐标及可用的本地证据。':'此步骤没有记录独立定位框；审查放行不能单独证明落点正确。'}</Paragraph>
      {target&&<Paragraph label="定位依据">{target.evidence}</Paragraph>}
      {cost&&<Paragraph label="本步成本声明"><dl className="costs">{Object.entries(cost).filter(([k])=>['premium_currency','tickets','money_minor','draw_count','free_remaining'].includes(k)).map(([key,value])=><div key={key}><dt>{{premium_currency:'钻石',tickets:'抽卡券',money_minor:'现金',draw_count:'抽取数量',free_remaining:'免费余次'}[key]}</dt><dd>{value==null?(d?.operation==='navigation'?'不适用':'未确认'):String(value)}</dd></div>)}</dl></Paragraph>}
    </>:<><div className="note-title"><ListChecks size={20}/><span>任务子目标</span></div>{run.subgoals.length?<ol className="subgoals">{run.subgoals.map((goal,i)=><li key={goal.id} className={goal.state}><span className="goal-number">{goal.state==='verified'?<Check size={14}/>:i+1}</span><div><strong>{goal.goal}</strong><p>{goal.expected_evidence}</p><span>{goal.state==='verified'?'已核验':goal.state==='active'?'当前子目标':'待进行'}</span></div></li>)}</ol>:<p className="muted">{local?`当前流程节点 ${step.workflow_node||'等待识别'}`:'模型尚未给出计划'}</p>}</>}
    </div>
  </section>;
}
function EventText({event}:{event:Event}){
  const name=phases[event.phase||'']||event.phase||'';
  if(event.event==='api_start')return <>{name}请求已发出</>;
  if(event.event==='api_reply')return <>{name}已返回 <span className="muted">· {((event.latency_ms||0)/1000).toFixed(1)} 秒</span></>;
  const names:Record<string,string>={replan:'重新规划',candidate_rejected:'候选未执行',target_rejected:'定位未通过',action_requested:'已请求设备输入',action_result:'设备输入已返回',target_review:event.matched?'独立位置核验通过':'独立位置核验未通过',state_resync:'同步动作状态',task_end:'任务结束',api_error:'模型请求失败',workflow_handoff:'流程交给模型观察',workflow_receipt_wait:'等待本地回执'};
  return <>{names[event.event]||event.event}{event.reason&&<span className="event-reason"> · {event.reason}</span>}</>;
}
function RunWorkspace({run}:{run:Run}){
  const [follow,setFollow]=useState(true),[selected,setSelected]=useState(0),[eventsOpen,setEventsOpen]=useState(false);
  const [now,setNow]=useState(Date.now());
  useEffect(()=>{if(run.status!=='running')return;const timer=setInterval(()=>setNow(Date.now()),1000);return()=>clearInterval(timer)},[run.id,run.status]);
  useEffect(()=>{setFollow(true);setSelected(0)},[run.id]);
  const index=follow?Math.max(0,run.steps.length-1):Math.min(selected,run.steps.length-1);
  const step=run.steps[index];const d=step?.decision||step?.intent;
  const elapsed=run.stats.elapsed_seconds??(run.status==='running'?Math.max(0,(now-new Date(run.started_at).getTime())/1000):null);
  const pending=run.events.filter(e=>['api_start','api_reply','api_error'].includes(e.event)).at(-1);
  const waiting=run.status==='running'&&pending?.event==='api_start'?Math.max(0,Math.floor((now-new Date(pending.timestamp).getTime())/1000)):null;
  const choose=(i:number)=>{setFollow(false);setSelected(i)};
  return <>
    <div className="workspace-title"><div><div className="kicker">AGENT WORKSPACE <span>/</span> {run.status==='running'?'实时任务':'历史回放'}</div><h1>运行现场 <span>{run.game}</span></h1></div><Tag status={run.status}/></div>
    <section className="instruction"><span className="instruction-icon"><Command size={21}/></span><div><div className="field-label">任务指令</div><p>{run.goal||'此记录没有保存任务指令'}</p></div><span className="read-only"><Eye size={13}/>只读观察</span></section>
    <div className="run-strip"><div className="current-phase"><RadioButton size={20} weight={run.status==='running'?'fill':'regular'}/><div><strong>{run.phase}</strong><span>当前步骤 {run.latest_step}{run.limits.max_steps?` / ${run.limits.max_steps}`:''}{waiting!==null?` · 已等待 ${waiting} 秒`:''}</span></div></div><div className="run-metrics"><div><span>设备输入</span><strong>{run.stats.executed_actions}<small>次</small></strong></div><div><span>模型请求</span><strong>{run.stats.api_calls}<small>次</small></strong></div><div><span>重新规划</span><strong>{run.stats.replans}<small>次</small></strong></div><div><span>运行耗时</span><strong className="metric-time">{duration(elapsed)}</strong></div></div></div>
    {run.reason&&<div className={`result-banner ${run.status==='completed'?'success':''}`}><WarningCircle size={18}/><p>{run.reason}</p></div>}
    <div className="step-heading"><div><h2>执行步骤</h2><span>{step?`正在查看第 ${step.number} 步`:'等待第一步'}</span></div><button className={`follow-button ${follow?'selected':''}`} onClick={()=>setFollow(!follow)} aria-pressed={follow}>{follow?<Pause size={14}/>:<Play size={14}/>} {follow?'跟随最新':'回到最新'}</button></div>
    <div className="step-nav" aria-label="选择执行步骤">{run.steps.map((s,i)=><button key={s.number} onClick={()=>choose(i)} className={`${i===index?'selected ':''}${s.effect?.outcome==='no_effect'?'ineffective':''}`} aria-label={`查看第 ${s.number} 步`} aria-pressed={i===index}><span>{String(s.number).padStart(2,'0')}</span>{s.dispatch?'已输入':'提案'}{s.effect?.outcome==='no_effect'&&<span className="failed-dot"/>}</button>)}</div>
    {step?<><div className="action-bar"><span className="action-kind">{actions[d?.move.action||'']||'等待决策'}</span><strong>{d?.target||'正在分析当前画面'}</strong><span className="dispatch-label">{step.dispatch?'已发出设备输入':'尚未执行'}</span><div className="step-arrows"><button className="icon" aria-label="上一步" disabled={index===0} onClick={()=>choose(index-1)}><ArrowLeft size={16}/></button><button className="icon" aria-label="下一步" disabled={index===run.steps.length-1} onClick={()=>choose(index+1)}><ArrowRight size={16}/></button></div></div><div className="main-grid"><Screen run={run} step={step}/><Notes step={step} run={run}/></div></>:<Empty title="等待第一步观察" detail="规划、定位和审查事件会按执行顺序出现在这里"/>}
    <section className="activity"><button className="activity-toggle" onClick={()=>setEventsOpen(!eventsOpen)} aria-expanded={eventsOpen}><FlowArrow size={18}/><h2>执行事件</h2><span>{run.event_count} 条原始记录</span><span className="activity-expand">{eventsOpen?'收起':'展开'}</span></button>{eventsOpen&&<ol className="event-list">{run.events.slice().reverse().map((event,i)=><li key={`${event.timestamp}-${i}`}><time>{time(event.timestamp)}</time><span className="event-step">{event.step?`步骤 ${event.step}`:'任务'}</span><div><EventText event={event}/></div></li>)}</ol>}</section>
    <footer><span><Clock size={13}/> {date(run.started_at)} {time(run.started_at)} 开始</span><span>{run.skill||run.task_id}</span><span>资源操作已尝试 {Object.values(run.progress.attempted||{}).reduce((a,b)=>a+b,0)} 次 · 已确认 {Object.values(run.progress.observed||{}).reduce((a,b)=>a+b,0)} 次</span></footer>
  </>;
}
function App(){
  const {runs,error,online,ready}=useCatalog(),[selected,setSelected]=useState(()=>location.hash.slice(1)),[search,setSearch]=useState(''),[onlyLive,setOnlyLive]=useState(false),[sidebar,setSidebar]=useState(false);
  const id=selected||runs[0]?.id||'';const {run,error:runError}=useRun(id);
  const visible=runs.filter(r=>(!onlyLive||r.status==='running')&&`${r.game} ${r.goal}`.toLowerCase().includes(search.toLowerCase()));
  const choose=(id:string)=>{setSelected(id);location.hash=id;setSidebar(false)};
  return <div className="app-shell"><aside className={sidebar?'sidebar open':'sidebar'}><div className="brand"><span><Command size={24} weight="bold"/></span><strong>MobileUse<small>AGENT CONSOLE</small></strong><button className="icon close-sidebar" aria-label="关闭侧栏" onClick={()=>setSidebar(false)}><X size={18}/></button></div><div className="sidebar-label">工作区</div><button className="workspace-link" onClick={()=>{setOnlyLive(false);setSearch('')}}><Monitor size={18}/>运行现场<ArrowUpRight size={15}/></button><div className="history-heading"><span>运行记录</span><span>{runs.length}</span></div><label className="search"><input aria-label="搜索运行记录" placeholder="搜索指令或应用…" value={search} onChange={e=>setSearch(e.target.value)}/><span>⌕</span></label><div className="history-filter"><button className={!onlyLive?'selected':''} onClick={()=>setOnlyLive(false)}>全部记录</button><button className={onlyLive?'selected':''} onClick={()=>setOnlyLive(true)}>进行中</button></div><nav className="run-list">{!ready?<div className="loading-lines"><i/><i/><i/></div>:visible.length?visible.map(r=><button key={r.id} className={`run-item ${id===r.id?'selected':''}`} onClick={()=>choose(r.id)}><div><span>{r.game}</span><span>{date(r.started_at)}</span></div><p>{r.goal||r.task_id}</p><div><span className={`mini-status ${r.status}`}>{statuses[r.status]||r.status}</span><span>步骤 {r.latest_step}</span></div></button>):<p className="sidebar-empty">{onlyLive?'当前没有进行中的任务':'没有匹配的运行记录'}</p>}</nav><div className="sidebar-bottom"><span className="connection-dot"/><div>本地运行面板<small>观察与回放</small></div><Eye size={17}/></div></aside><main><header className="topbar"><div><button className="icon" aria-label="切换侧栏" onClick={()=>setSidebar(!sidebar)}><SidebarSimple size={19}/></button><span>工作区</span><span className="slash">/</span><strong>运行现场</strong></div><span className={`connection ${online?'':'offline'}`}>{online?<WifiHigh size={16}/>:<WifiSlash size={16}/>} {online?'事件已连接':'连接中 / 自动重连'}</span></header><div className="workspace">{error||runError?<div className="error-state" role="alert"><WarningCircle size={24}/><h2>暂时无法读取记录</h2><p>{error||runError}</p><button onClick={()=>location.reload()}>重新连接</button></div>:run?<RunWorkspace run={run}/>:!ready||id?<div className="workspace-skeleton" aria-label="正在加载运行记录"><i/><i/><i/></div>:<Empty title="还没有运行记录" detail="使用原有入口发起任务后，这里会实时显示指令、步骤、截图和模型说明。"/>}</div></main></div>;
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
