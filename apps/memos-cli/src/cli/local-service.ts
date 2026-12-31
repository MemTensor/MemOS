import { fork } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { manageService, preflightRestart } from '../runtime/manage.ts';
import { compatible, endpoint, localUrl, managedAlive, matchesEndpoint, probeHealth, probeViewer, remaining, startupActive, supportedNode, ProbeError } from '../runtime/service-state.ts';

type Check = { module: string; code: string; ms: number };
interface Report {
    exitCode: number; code: string; node: string; checks: Check[]; canRestart: boolean; action: string;
    external: boolean; startupLocked?: boolean; pid?: number; revision?: string; state?: string;
    fileIO?: string; oldestPendingMs?: number; capture?: string; upload?: string; pendingReviews?: number;
    eventLoopDelayMs?: number; queued?: number; rejected?: number; reason?: string;
}
const initial = (): Report => ({
    exitCode:2, code:'SERVICE_UNAVAILABLE', node:process.versions.node, checks:[], canRestart:false,
    external:!!process.env.MEMOS_PM_URL, action:'检查本地服务地址，未启动时请运行 npm run viewer。'
});
async function summary(url: string, deadline: number) {
    try {
        const response = await fetch(localUrl(url) + '/api/runtime/diagnostics', {
            redirect:'error', signal:AbortSignal.timeout(Math.min(900,remaining(deadline))),
        });
        if (!response.ok) return;
        const details = await response.json() as Record<string,unknown>;
        const metrics: Partial<Report> = {};
        for (const key of ['pendingReviews','eventLoopDelayMs','queued','rejected'] as const) {
            const value=details[key];
            if (typeof value === 'number' && Number.isSafeInteger(value) && value>=0) metrics[key]=value;
        }
        return metrics;
    } catch { /* Older servers have no diagnostic summary. */ }
}

const safeState = (value?: string) => typeof value === 'string' && /^[a-z]{1,24}$/.test(value) ? value : 'unknown';
async function diagnose() {
    const report = initial(), start = Date.now(), deadline = start + 4250;
    const check = (module: string, code: string, since: number) => {
        report.checks.push({module,code,ms:Date.now()-since});
        process.send?.({report});
    };
    const supported = supportedNode();
    check('node',supported?'OK':'NODE_UNSUPPORTED', start);
    const saved = report.external ? null : endpoint();
    report.startupLocked = !report.external && startupActive();
    const target = process.env.MEMOS_PM_URL || saved?.url;
    if (!target) {
        if (report.startupLocked || managedAlive()) {
            report.code='SERVICE_OWNERSHIP_UNKNOWN'; report.exitCode=3;
            report.action='检测到活动实例或启动锁，未确认服务归属，请稍后重试。';
            check('service',report.code,start);
            return report;
        }
        check('service','NOT_RUNNING',start);
        report.code='NOT_RUNNING';
        return report;
    }
    const identity = () => {
        report.exitCode=3; report.code='SERVICE_OWNERSHIP_UNKNOWN'; report.canRestart=false;
        report.action='请核对本地服务地址、实例归属与协议版本，未修改任何服务。';
        return report;
    };
    let url: string;
    try { url = localUrl(target); } catch { return identity(); }
    const at = Date.now();
    let health;
    try { health=await probeHealth(url,remaining(deadline)); }
    catch (e) {
        if (e instanceof Error && e.message === 'SERVICE_OWNERSHIP_UNKNOWN') return identity();
        check('health','UNREACHABLE',at);
        return report;
    }
    const current={url,health,saved};
    if (!compatible(current) || !matchesEndpoint(current)) return identity();
    report.pid=typeof health.pid === 'number' ? health.pid : undefined;
    report.revision=health.runtimeRevision && /^[a-f0-9]{64}$/.test(health.runtimeRevision) ? health.runtimeRevision : undefined;
    report.state=safeState(health.state);
    const caps=health.capabilities;
    report.fileIO=safeState(caps?.fileIO);
    report.capture=safeState(caps?.capture);
    report.upload=safeState(caps?.upload);
    if (caps?.reason && /^IO_[A-Z_]{1,50}$/.test(caps.reason)) report.reason=caps.reason;
    if (typeof caps?.oldestPendingMs === 'number') report.oldestPendingMs=caps.oldestPendingMs;
    check('health','OK',at);
    const viewerStart=Date.now();
    const metrics=summary(url,deadline);
    let viewerFailure: ProbeError['code'] | undefined;
    try { await probeViewer(url,health,deadline); }
    catch (error) {
        if (!(error instanceof ProbeError)) throw error;
        viewerFailure=error.code;
    }
    check('viewer',viewerFailure ?? 'OK',viewerStart);
    Object.assign(report,await metrics);
    let restartFailure: string | undefined;
    if (!report.external && health.instanceId && !report.startupLocked && supported) {
        const before=Date.now();
        try { await preflightRestart(health); report.canRestart=true; }
        catch (error) {
            const code=(error as NodeJS.ErrnoException).code;
            restartFailure=code && ['VIEWER_ASSET_INVALID','VIEWER_UNAVAILABLE','PROBE_TIMEOUT','RELEASE_UNAVAILABLE','REPAIR_LOCKED','RESET_LOCKED'].includes(code)
                ? code : 'RESTART_NOT_SAFE';
            check('restart',restartFailure,before);
            if (health.state!=='ready') restartFailure=undefined;
        }
    }
    const degraded = [report.fileIO,report.capture,report.upload].some(value=>['busy','stalled','degraded','recovering','stopped','failed'].includes(value));
    const failure = restartFailure==='VIEWER_ASSET_INVALID' ? restartFailure : viewerFailure ?? restartFailure;
    const code = failure ?? (!supported ? 'NODE_UNSUPPORTED' : report.startupLocked || health.state && health.state!=='ready'
        ? 'SERVICE_TRANSITION' : degraded ? 'SERVICE_DEGRADED' : 'OK');
    report.code=code;
    report.exitCode=code==='OK'?0:1;
    report.action=code==='OK'?'本地服务可用。':code==='NODE_UNSUPPORTED'?'请使用 Node.js 24.12.0 或更高版本。'
        :code==='REPAIR_LOCKED'?'检测到修复锁，请待修复结束后重试。'
        :code==='RESET_LOCKED'?'检测到清理锁，请待清理结束后重试。'
        :code==='RELEASE_UNAVAILABLE'?'运行版本缺失或不兼容，请先检查安装。'
        :code==='PROBE_TIMEOUT' && restartFailure===code?'读取磁盘上的 Viewer 资源超时，请检查本地文件系统并稍后重试。'
        :code==='VIEWER_UNAVAILABLE' && restartFailure===code?'无法读取磁盘上的 Viewer 资源，请检查安装和权限。'
        :code==='VIEWER_ASSET_INVALID'?'Viewer 资源校验失败，请检查运行版本和安装资源。'
        :code==='PROBE_TIMEOUT' || code==='VIEWER_UNAVAILABLE'
            ? (code==='PROBE_TIMEOUT'?'Viewer 响应超时。':'Viewer 暂时不可用。')
                +(report.capture==='ok'?'采集正常。':'')
                +'请稍后重试。'+(report.external?'如仍异常，请联系指定服务的管理程序。':report.canRestart?'如仍异常，可运行 memos restart。':'')
        :code==='SERVICE_TRANSITION'?'服务切换中，请稍后重试。':report.canRestart?'请稍后重试，持续异常时可运行 memos restart。'
        :report.external?'请联系指定服务的管理程序。':'请核对安装资源和服务归属。';
    return report;
}

// Bound even a synchronous filesystem stall in the diagnostic process. Keep the latest completed checks.
function boundedDoctor(): Promise<Report> {
    return new Promise(resolve=>{
        const child=fork(fileURLToPath(import.meta.url),[],{stdio:['ignore','ignore','ignore','ipc'],execArgv:[]});
        let report=initial(), done=false;
        const finish=(success=false)=>{
            if (done) return;
            done=true; clearTimeout(timer);
            if (!success) {
                report={...report,exitCode:report.pid?1:2,code:'PROBE_TIMEOUT',canRestart:false,action:'诊断未能完成，请检查本地文件系统和服务状态。'};
            }
            // The diagnostic helper is our own read-only child. A timed out native read can keep it alive.
            if (child.connected) child.disconnect();
            if (!success && child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
            child.unref();
            resolve(report);
        };
        const timer=setTimeout(()=>finish(),4700);
        child.on('message',(message:{report:Report;done?:boolean})=>{
            report=message.report;
            if (message.done) finish(true);
        });
        child.once('error',()=>finish());
        child.once('exit',()=>finish());
    });
}
if (import.meta.main && process.send) {
    const report=await diagnose().catch(initial);
    process.send({report,done:true},()=>process.exit(0));
}

export const serviceHelp='本地服务管理\n  memos doctor [--json]\n  memos restart\n';
export async function runLocal(args:string[]) {
    const doctor=args[0]==='doctor';
    if (args.length===2 && ['-h','--help'].includes(args[1]!)) {process.stdout.write(serviceHelp); return 0;}
    if (args.length!==1 && !(doctor && args.length===2 && args[1]==='--json')) {process.stderr.write(serviceHelp); return 1;}
    if (doctor) {
        const r=await boundedDoctor();
        process.stdout.write(args[1]==='--json' ? JSON.stringify(r)+'\n' :
            ['MemOS '+r.code+' · Node.js '+r.node+(r.pid?' · PID '+r.pid:''),
                ...r.checks.map(check=>check.module+'  '+check.code+'  '+check.ms+' ms'),
                '文件 I/O '+(r.fileIO??'unknown')+' · 采集 '+(r.capture??'unknown')+' · 上传 '+(r.upload??'unknown'),
                '等待队列 '+(r.queued??'未知')+' · 最久等待 '+(r.oldestPendingMs??'未知')+' ms · 事件循环延时 '+(r.eventLoopDelayMs??'未知')+' ms',
                '待核对上传批次 '+(r.pendingReviews??'未知')+' · 允许重启 '+(r.canRestart?'是':'否'), r.action].join('\n')+'\n');
        return r.exitCode;
    }
    try {
        const ready=await manageService('restart',undefined,message=>process.stderr.write(message+'\n'));
        const reviews=(await summary(ready.url,Date.now()+1000))?.pendingReviews;
        const details = 'PID '+ready.pid+' · 待核对上传批次 '+(reviews??'未知');
        if (ready.viewerError) {
            process.stderr.write('核心服务已重启。'+details+'。Viewer 异常，采集和上传服务已保留。'
                +ready.viewerError+'。请运行 memos doctor 查看恢复建议。\n');
            return 1;
        }
        process.stdout.write('本地服务已就绪。'+details+' · Viewer '+ready.url+'\n');
        return 0;
    } catch (error) {
        process.stderr.write('重启未完成。'+(error instanceof Error?error.message:'SERVICE_UNAVAILABLE')+' 请运行 memos doctor。\n');
        return 1;
    }
}
