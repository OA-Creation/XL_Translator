import os
from core.translation_core.rules_qa import self_heal_deterministic_qa
from core.translation_review import AmountReview
from engines.openai_engine import OpenAIEngine

E = [  # source, translation, right?
 ("fr","合同总价为 12.6 万元。","Le prix total du contrat est de 126 000 yuans.",1),
 ("fr","合同总价为 4.8 万元。","Le prix total du contrat est de 4 800 yuans.",0),
 ("fr","合同总价为 4.8 万元。","Le prix total du contrat est de 4,8 yuans.",0),
 ("fr","合同总价为 4.8 万元。","Le prix total du contrat est de 48.000 yuans.",1),
 ("fr","项目总投资 3.2 亿元。","Investissement total du projet : 320 millions de yuans.",1),
 ("fr","项目总投资 3.2 亿元。","Investissement total du projet : 3,2 millions de yuans.",0),
 ("fr","项目总投资 3.2 亿元。","Investissement total du projet : 3,2 milliards de yuans.",0),
 ("fr","土方量约 3.5 万立方米。","Volume de terrassement : environ 35 000 m³.",1),
 ("fr","土方量约 3.5 万立方米。","Volume de terrassement : environ 35 000.",0),
 ("fr","罚款 20 万元，分 3 期支付。","Une pénalité de 200 000 yuans, payable en 3 fois.",1),
 ("fr","罚款 20 万元，分 3 期支付。","Une pénalité de 20 000 yuans, payable en 3 fois.",0),
 ("fr","年产量为 1.2 亿件。","La production annuelle est de 0,12 milliard de pièces.",1),
 ("en","The total is given below: 合计 12.6 万元","Total: CNY 126,000",1),
 ("en","合计 4.8 万元","Total: CNY 4,800",0),
 ("en","合计 4.8 万元","Total: RMB 48,000",1),
 ("en","注册资本 1亿2000万元","Registered capital: RMB 120 million",1),
 ("en","注册资本 1亿2000万元","Registered capital: RMB 12 million",0),
 ("en","预算 3~5 万元","Budget: CNY 30,000–50,000",1),
 ("en","预算 3~5 万元","Budget: CNY 3–50,000",0),
 ("en","参观人数达几十万人。","Visitors numbered in the hundreds of thousands.",1),
 ("en","参观人数达几十万人。","Visitors numbered in the tens of thousands.",0),
 ("en","保证金三万五千元","Deposit: CNY 35,000",1),
 ("en","保证金三万五千元","Deposit: CNY 30,500",0),
 ("en","保证金为 10 万美元。","The deposit is CNY 100,000.",0),
 ("en","保证金为 10 万美元。","The deposit is USD 0.1 million.",1),
 ("en","设备费 126 万元，安装费 8.5 万元。","Equipment: CNY 1.26 million; installation: CNY 85,000.",1),
 ("en","设备费 126 万元，安装费 8.5 万元。","Equipment: CNY 1.26 million; installation: CNY 8,500.",0),
 ("en","耐压一万伏。","Withstands 10 kV.",1),
]
def main():
    import core.text_transport as tt
    use=[0,0,0]; old=tt.record_usage
    def rec(u):
        old(u)
        if isinstance(u,dict): use[0]+=1; use[1]+=u.get('prompt_tokens') or 0; use[2]+=u.get('completion_tokens') or 0
    tt.record_usage=rec
    eng=OpenAIEngine(api_key=os.environ["RELAY_LUNA_API_KEY"],model="gpt-6-luna",base_url=os.environ["RELAY_BASE_URL"],model_role="translation")
    bad=0; asked=0; req=0
    for run in range(3):
        for lang in ("fr","en"):
            rows=[(i,s,t) for i,(l,s,t,_) in enumerate(E) if l==lang]
            r=AmountReview(eng,source_lang="zh",target_lang=lang,concurrency=2)
            out=r.check([(str(i),s,t) for i,s,t in rows]); req+=r.requests
            for i,s,t in rows:
                asked+=1; v=out.get(str(i)); want="equivalent" if E[i][3] else "not_equivalent"
                got=v.verdict if v else "none"
                if got!=want: bad+=1; print("MISS",run,s,"|",t,"|",got,"|",v.reason if v else "")
    print(f"verdicts {asked}, misses {bad}, requests {req}")
    for lang in ("fr","en"):
        pairs={}
        for l,s,t,ok in E:
            if l==lang and not ok: pairs[s]=t
        r=AmountReview(eng,source_lang="zh",target_lang=lang)
        o=self_heal_deterministic_qa(dict(pairs),target_lang=lang,source_lang="zh",engine=eng,
            system_prompt=f"Translate the text from Chinese into {'French' if lang=='fr' else 'English'}. Output only the translation.",review_amounts=r,log=lambda *a:None)
        print(lang,"wrong",len(pairs),"fixed",len(o.fixed),"flagged",len(o.flagged),"amount requests",r.requests,"retry calls",o.retry_calls)
        for s,t in o.fixed.items(): print("  ",s,"->",t)
        for f in o.flagged: print("   FLAG",f)
    print('usage: responses, prompt tokens, completion tokens',use)
