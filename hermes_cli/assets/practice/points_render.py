from itertools import product
from cards import cards
from total import total as score_points
from streak import streak
from retry_items import retry_items
from marks import marks
from remaining import remaining
from score import score
from progress import progress
from missed import missed

qs=cards([(3,4),(6,7),(0,9)])
expected=[p for a,b,p in qs]
choices=[(None,12,15),(None,42,48),(None,0,9)]
styles=[]
results=[]
for indices in product(range(3),repeat=3):
    guesses=[c[i] for c,i in zip(choices,indices)]
    key=''.join(map(str,indices))
    selector=''.join(f':has(#q{i}-{j}:checked)' for i,j in enumerate(indices))
    styles.append('main'+selector+' #r'+key+'{display:block}')
    n,total=score(expected,guesses)
    labels=marks(expected,guesses)
    todo=remaining(guesses)
    wrong=missed(expected,guesses)
    assert progress(expected,guesses)==(n,3-total)
    assert todo==[i+1 for i,g in enumerate(guesses) if g is None]
    assert labels==['blank' if g is None else 'correct' if g==e else 'retry' for g,e in zip(guesses,expected)]
    assert n==labels.count('correct') and total==3-labels.count('blank')
    assert wrong==[i for i,s in enumerate(labels) if s=='retry']
    status='Still to answer: '+', '.join(map(str,todo)) if todo else 'All answered'
    hint='Try again: '+', '.join(f'{qs[i][0]} × {qs[i][1]}' for i in wrong) if wrong else ('Round complete!' if n==3 else 'Keep going')
    points=score_points(labels)
    assert points==2*n-len(wrong)
    best=streak(labels)
    retries=retry_items(labels)
    assert best==max(map(len,''.join('1' if label=='correct' else ' ' for label in labels).split()),default=0)
    assert retries==[i+1 for i in wrong]
    retry_text=', '.join(map(str,retries)) or 'none'
    results.append(f'<section id="r{key}"><div class="points">Points: {points} / 6</div><strong>{n} correct · {total} attempted</strong><p>{status}</p><p>{hint}</p><div class="streak">Best streak: {best}</div><div class="retry-items">Retry: {retry_text}</div></section>')
print("""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">
<title>Quick Recall · Practice</title><style>
body{background:#102139;color:white;font:17px system-ui;max-width:26rem;margin:4vh auto;padding:0 5%}
fieldset{padding:12px 0 18px;border:0;margin:0}legend{font-weight:bold;font-size:22px}
label{display:inline-flex;justify-content:center;align-items:center;width:31%;min-height:50px;border-radius:12px;background:#213955;cursor:pointer}
label:has(:checked){background:#85f4cc;color:#102139}label:focus-within{outline:3px solid orange}input{margin-right:7px}
.points{font-size:1.55rem;font-weight:700;margin-bottom:.4rem}section{display:none;background:#213955;padding:18px;border-radius:14px}strong{color:#85f4cc;font-size:20px}p{margin:8px 0}
@supports selector(:has(*)){aside{display:none}}""")
print(''.join(styles))
print('</style><main><h1>Quick Recall</h1><p>Correct +2 · Wrong −1 · Skip 0<br>Change an answer to update your score.</p>')
for i,(a,b,_) in enumerate(qs):
    print(f'<fieldset><legend>{a} × {b}</legend>')
    for j,g in enumerate(choices[i]):
        print(f'<label><input type="radio" id="q{i}-{j}" name="q{i}" {"checked" if j==0 else ""}>{g if j else "Skip"}</label>')
    print('</fieldset>')
print('<aside>Use a current browser to see your score.</aside><div role="status">'+''.join(results)+'</div></main></html>')
