"""Measure cumulative synthetic meeting histories, immutable archive verification."""
from pathlib import Path
from datetime import date,timedelta
from hashlib import sha256
from time import perf_counter
from statistics import median
import argparse
import tempfile,shutil,subprocess,sys,json,platform,os

def check(condition,message):
    if not condition:raise AssertionError(message)
def measure(root,cli,*args):
    start=perf_counter()
    p=subprocess.run([sys.executable,'-B','-X','utf8',str(cli),'--project',str(root),*map(str,args)],
                     capture_output=True,text=True,encoding='utf-8',timeout=300)
    dt=perf_counter()-start
    check(p.returncode==0,(args,p.returncode,p.stderr))
    return dt,json.loads(p.stdout)
def bytes_of(folder):
    return {p.relative_to(folder).as_posix():p.read_bytes() for p in folder.rglob('*') if p.is_file()}
def tree_bytes(folder):
    return sum(p.stat().st_size for p in folder.rglob('*') if p.is_file())


def run(source,max_n):
    with tempfile.TemporaryDirectory(prefix='meeting-growth-') as tmp:
        temp=Path(tmp);skill=temp/'frozen'
        shutil.copytree(source,skill,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        frozen_sha=sha256(json.dumps({p.relative_to(skill).as_posix():sha256(p.read_bytes()).hexdigest() for p in skill.rglob('*') if p.is_file()},
                                     sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        cli=skill/'scripts/meeting.py'
        sys.path.insert(0,str(skill/'tests'))
        from test_review import decide_basic
        from mp_io import put,load,META
        import project_flow as flow,review,protocol_history as ph,history_index as hi
        root=temp/'project';root.mkdir()
        shutil.copyfile(skill/'assets/demo/input.xlsx',root/'Основа.xlsx')
        initial_tasks=len(hi.task_ids(root,(root/'Основа.xlsx').read_bytes()))
        print('frozen_sha',frozen_sha,'initial_tasks',initial_tasks,'python',sys.version.split()[0],platform.platform(),'cpus',os.cpu_count(),file=sys.stderr,flush=True)
        records=[];milestones=[];first_run=None;first_saved=None;archived={};task_id=None
        for i in range(1,max_n+1):
            title=f"Проверить комплект №{i:03d}"
            source=root/f"Встреча-{i:03d}.txt"
            put(source,title+" завтра.\n\nБез согласования не начинать.")
            day=(date(2031,1,1)+timedelta(days=i-1)).isoformat()
            start_s,start=measure(root,cli,'start','--source',source.name,'--date',day,'--date-basis','Синтетическая хронология')
            check(start["action"]=="created",start)
            case=flow.meeting_path(root,start["case_id"])
            def draft_change(draft):
                draft['items'][0]['title']=title
                draft['operations'][0]['values']['D']=title
            t=perf_counter()
            decide_basic(root,case,draft_change)
            decide_s=perf_counter()-t
            plan=review.verified_plan(root,case)
            task_id=task_id or plan["operations"][0]["task_id"]
            publish_s,result=measure(root,cli,'publish','--case',case.name)
            run=root/META/'history'/result['run']
            archived[run.name]=bytes_of(run)
            if i==1:
                first_run=run
                first_saved=bytes_of(run)
            check(bytes_of(first_run)==first_saved,'First run files changed')
            rec={'n':i,'start_s':start_s,'decide_s':decide_s,'publish_s':publish_s}
            records.append(rec)
            print(f'{i:02} start={start_s:.3f}s decide={decide_s:.3f}s publish={publish_s:.3f}s',file=sys.stderr,flush=True)
            if i in {1,5,10,20,30,max_n}:
                verify_times=[];search_times=[]
                for _ in range(3):
                    v,summary=measure(root,cli,'verify')
                    verify_times.append(v)
                    h=summary['history']
                    check(h['runs']==i and h['tasks']==initial_tasks+i and h['current_state']=='match' and not summary['unfinished'],summary)
                    check(len(summary['cases'])==i,'Wrong case count')
                    s,results=measure(root,cli,'search','--task-id',task_id,'--kind','meeting')
                    search_times.append(s)
                    check(bool(results) and all(x['task_id']==task_id for x in results),'Invalid search answer')
                check(all(bytes_of(root/META/'history'/runname)==expected for runname,expected in archived.items()),'Old run bytes changed')
                milestone={**rec,'verify_times_s':verify_times,'verify_median_s':median(verify_times),
                           'search_times_s':search_times,'search_median_s':median(search_times),
                           'cases':i,'runs':h['runs'],'tasks':h['tasks'],'search_results':len(results),
                           'preserved_run_files':sum(len(v) for v in archived.values()),'history_bytes':tree_bytes(root/META/'history'),
                           'project_bytes':tree_bytes(root)}
                milestones.append(milestone)
                print('MILESTONE',json.dumps(milestone,ensure_ascii=False),file=sys.stderr,flush=True)
        result={'schema_version':1,'frozen_sha256':frozen_sha,'python':sys.version.split()[0],'platform':platform.platform(),'cpu_count':os.cpu_count(),
                'initial_tasks':initial_tasks,'meetings':len(records),'measurements':records,'milestones':milestones}
        return result

def meeting_count(value):
    try:
        n=int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Число встреч должно быть целым") from None
    if not 1<=n<=30:
        raise argparse.ArgumentTypeError("Число встреч: от 1 до 30")
    return n

def main():
    parser=argparse.ArgumentParser(description="Синтетический замер роста накопительного протокола")
    parser.add_argument("--root",type=Path,default=Path(__file__).resolve().parents[2],
                        help="Корень репозитория или каталог meeting-protocol")
    parser.add_argument("--meetings",type=meeting_count,default=30,help="Число встреч 1–30 (по умолчанию 30)")
    parser.add_argument("--report",type=Path,help="Новый JSON-отчёт; не перезаписывает существующие файлы")
    args=parser.parse_args()
    if args.report and args.report.exists():
        parser.error("Файл отчёта уже существует")
    source=args.root.resolve()
    if (source/"meeting-protocol/scripts/meeting.py").is_file():
        source/= "meeting-protocol"
    for required in ("scripts/meeting.py","tests/test_review.py","assets/demo/input.xlsx"):
        if not (source/required).is_file():
            parser.error(f"Нет исходного файла: {required}")
    try:
        report=run(source,args.meetings)
        text=json.dumps(report,ensure_ascii=False,indent=2)+"\n"
        if args.report:
            with args.report.open("x",encoding="utf-8") as file:
                file.write(text)
        else:
            sys.stdout.write(text)
    except Exception as exc:
        print(f"Проверка не завершена: {exc}",file=sys.stderr)
        return 2
    print(f"PASS: {report['meetings']} встреч; старые архивы не изменились",file=sys.stderr)
    return 0

if __name__=="__main__":
    sys.exit(main())
