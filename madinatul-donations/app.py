import smtplib, ssl, re
from email.message import EmailMessage
import os, sqlite3, secrets, hmac, hashlib, time, json, csv, io, base64
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from contextlib import contextmanager
from datetime import datetime, timezone
import requests
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.routing import Route, Mount
from starlette.concurrency import run_in_threadpool

ROOT=Path(__file__).parent
DB=os.getenv('DATABASE_PATH',str(ROOT/'donations.sqlite3'))
BASE=os.getenv('PUBLIC_BASE_URL','http://localhost:8000').rstrip('/')
KEY=os.getenv('STRIPE_SECRET_KEY',''); WEBHOOK=os.getenv('STRIPE_WEBHOOK_SECRET','')
RECIPIENT='MADINATUL ULOOM INC'; ZELLE_CONTACT=os.getenv('ZELLE_RECIPIENT','madinatululoom1819@gmail.com'); ADMIN=os.getenv('ADMIN_PASSWORD','')
CARD_ENABLED=os.getenv('CARD_ENABLED','true').strip().lower()=='true'
TEST_MODE=CARD_ENABLED and KEY.startswith(('sk_test_','rk_test_'))
LIVE_MODE=CARD_ENABLED and KEY.startswith(('sk_live_','rk_live_'))
SECURE=BASE.startswith('https://'); LOCAL=urlparse(BASE).hostname in ('localhost','127.0.0.1')
ZELLE_READY=os.getenv('ZELLE_ENABLED','').lower()=='true' and SECURE and (LIVE_MODE or not CARD_ENABLED) and (ROOT/'static/zelle-qr.png').is_file()
STRIPE_READY=bool((TEST_MODE or LIVE_MODE) and WEBHOOK and (SECURE or (LOCAL and TEST_MODE)))
# Keep the existing campaign ID for previously created checkout sessions and webhook retries.
CAMPAIGN='gym-5000'; GOAL=400000
SMTP_HOST=os.getenv('SMTP_HOST',''); SMTP_PORT=int(os.getenv('SMTP_PORT','587')); SMTP_USER=os.getenv('SMTP_USER',''); SMTP_PASSWORD=os.getenv('SMTP_PASSWORD',''); RECEIPT_FROM=os.getenv('RECEIPT_FROM',''); SMTP_READY=bool(SMTP_HOST and RECEIPT_FROM and not TEST_MODE)
ENV=Environment(loader=FileSystemLoader(ROOT/'templates'),autoescape=select_autoescape(['html']))
@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row
    try:
        c.execute('''CREATE TABLE IF NOT EXISTS donations(id INTEGER PRIMARY KEY, method TEXT NOT NULL, amount INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '', reference TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(method,reference))''')
        c.execute("""CREATE TABLE IF NOT EXISTS receipts(donation_id INTEGER PRIMARY KEY, status TEXT NOT NULL, updated TEXT NOT NULL)""")
        yield c; c.commit()
    finally: c.close()
def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')
def money(c): return f'${c/100:,.2f}'
def total(c): return c.execute("SELECT COALESCE(SUM(amount),0) FROM donations WHERE status='confirmed'").fetchone()[0]
def amount(s):
    try:
        n=Decimal(s)
        if not n.is_finite() or not Decimal('1')<=n<=Decimal('50000') or n*100!=(n*100).to_integral_value(): raise ValueError()
        return int(n*100)
    except (InvalidOperation,ValueError,TypeError): raise ValueError('Enter an amount from $1 to $50,000, with no more than two decimal places.')
def valid_email(value):
    return isinstance(value,str) and len(value)<=160 and bool(re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",value))
def deliver_receipt(donation_id):
    # Claim once before SMTP; uncertain deliveries require an administrator to review.
    with db() as c:
        row=c.execute("SELECT * FROM donations WHERE id=? AND status='confirmed' AND method!='zelle'",(donation_id,)).fetchone()
        if not row or not valid_email(row['email']): return 'no email'
        c.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?)",(donation_id,'pending',now()))
        if not SMTP_READY: return 'email service not configured'
        if not c.execute("UPDATE receipts SET status='sending',updated=? WHERE donation_id=? AND status='pending'",(now(),donation_id)).rowcount: return 'already processed'
    try:
        msg=EmailMessage(); msg['From']=RECEIPT_FROM; msg['To']=row['email']; msg['Subject']='Your contribution receipt | Madinatul Uloom'
        method={'stripe':'Credit / Debit Card','zelle':'Zelle','cash':'Cash','check':'Check'}.get(row['method'],'Contribution')
        msg.set_content(f"Assalamu Alaikum,\n\nJazakAllahu Khairan for your generous support of Madinatul Uloom. We are pleased to confirm receipt of your contribution towards our Recreation Center. Your generosity helps create a welcoming space for our students to play, relax and recharge.\n\nAmount: {money(row['amount'])} USD\nPayment method: {method}\nReceipt number: MU-GYM-{row['id']}\nDate recorded (UTC): {row['created'][:10]}\n\nMay Allah accept your generosity and reward you abundantly.\n\nWith sincere gratitude,\n\nMadinatul Uloom Inc\n2010 Clinton St, Buffalo, NY 14206\n(716) 292-5956\n\nThis is a payment acknowledgment, not a determination of tax deductibility.")
        with smtplib.SMTP(SMTP_HOST,SMTP_PORT,timeout=12) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if SMTP_USER: smtp.login(SMTP_USER,SMTP_PASSWORD)
            smtp.send_message(msg)
        status='sent'
    except Exception:
        # SMTP errors can be ambiguous: review provider logs before retrying.
        status='review'
    with db() as c: c.execute('UPDATE receipts SET status=?,updated=? WHERE donation_id=?',(status,now(),donation_id))
    return status
def send_acknowledgment(row):
    if not SMTP_READY: return False
    try:
        msg=EmailMessage(); msg['From']=RECEIPT_FROM; msg['To']=row['email']; msg['Subject']='Thank you for supporting our students | Madinatul Uloom'
        msg.set_content(f"Assalamu Alaikum, {row['name']},\n\nJazakAllahu Khairan for your generosity and for supporting our Recreation Center. We have received your Zelle contribution submission of {money(row['amount'])}.\n\nReference: {row['reference']}\n\nThis email acknowledges the contribution details you submitted. No further action is needed at this time.\n\nMay Allah accept your generosity and reward you abundantly.\n\nWith gratitude,\nMadinatul Uloom Inc\n2010 Clinton St, Buffalo, NY 14206\n(716) 292-5956")
        with smtplib.SMTP(SMTP_HOST,SMTP_PORT,timeout=12) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if SMTP_USER: smtp.login(SMTP_USER,SMTP_PASSWORD)
            smtp.send_message(msg)
        return True
    except Exception: return False

def csrf(request): return request.cookies.get('donation_csrf') or secrets.token_urlsafe(32)
def page(request, template, **ctx):
    token=csrf(request); result=HTMLResponse(ENV.get_template(template).render(csrf=token,**ctx)); result.set_cookie('donation_csrf',token,httponly=True,secure=SECURE,samesite='strict',path='/'); result.headers['Cache-Control']='no-store'; return result
async def fields(request):
    if 'application/x-www-form-urlencoded' not in request.headers.get('content-type',''): raise ValueError('Invalid form.')
    body=await request.body()
    if len(body)>8192: raise ValueError('Form too large.')
    f={k:v[-1] for k,v in parse_qs(body.decode(),keep_blank_values=True).items()}
    token=request.cookies.get('donation_csrf','')
    if not token or not hmac.compare_digest(token,f.get('csrf','')): raise ValueError('Refresh the page and try again.')
    return f
def flash(request,text): return RedirectResponse('/?notice='+requests.utils.quote(text,safe='')+'#give',303)
async def home(request):
    with db() as c: raised=total(c)
    return page(request,'index.html',memo='Rec-'+secrets.token_hex(5).upper(),logo='/static/logo.jpg',room_a='/static/room-a.jpg',room_b='/static/room-b.jpg',raised_label=money(raised),goal_label=f'${GOAL/100:,.0f}',percent=min(100,round(raised/GOAL*100,2)),preview=False,testmode=TEST_MODE,message=request.query_params.get('notice','')[:250],stripe_ready=STRIPE_READY,zelle_ready=ZELLE_READY,zelle_recipient=RECIPIENT,zelle_contact=ZELLE_CONTACT,zelle_qr='/static/zelle-qr.png' if ZELLE_READY else '')
async def donate(request):
    try:
        f=await fields(request); cents=amount(f.get('amount')); method=f.get('method')
        if method=='zelle' and ZELLE_READY:
            name=f.get('name','').strip(); email=f.get('email','').strip(); memo=f.get('memo','')
            if not name or len(name)>100 or (email and not valid_email(email)) or not re.fullmatch(r'(?:Gym|Rec)-[A-F0-9]{10}',memo): raise ValueError('Please enter your name and, if provided, a valid email address.')
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                existing=c.execute("SELECT id FROM donations WHERE method='zelle' AND reference=?",(memo,)).fetchone()
                if existing: return flash(request,'Thank you! Your contribution details have already been submitted.')
                if c.execute("SELECT COUNT(*) FROM donations WHERE method='zelle' AND lower(email)=lower(?) AND datetime(created)>=datetime('now','-1 day')",(email,)).fetchone()[0]>=3: raise ValueError('Please contact the school office for assistance with additional submissions.')
                donation_id=c.execute('INSERT INTO donations(method,amount,name,email,reference,status,created) VALUES(?,?,?,?,?,?,?)',('zelle',cents,name,email,memo,'pending',now())).lastrowid
                row=c.execute('SELECT * FROM donations WHERE id=?',(donation_id,)).fetchone()
            return flash(request,'JazakAllahu Khairan! Thank you for supporting our students. Your contribution details have been submitted.')
        if method=='stripe' and STRIPE_READY:
            params={'mode':'payment','success_url':BASE+'/?notice=JazakAllahu%20Khairan!%20Your%20receipt%20will%20be%20emailed%20after%20payment%20confirmation.#give','cancel_url':BASE+'/#give','line_items[0][price_data][currency]':'usd','line_items[0][price_data][product_data][name]':'Madinatul Uloom Recreation Center contribution','line_items[0][price_data][unit_amount]':str(cents),'line_items[0][quantity]':'1','metadata[campaign]':CAMPAIGN,'payment_intent_data[metadata][campaign]':CAMPAIGN}
            def checkout():
                r=requests.post('https://api.stripe.com/v1/checkout/sessions',auth=(KEY,''),data=params,timeout=15); r.raise_for_status(); return r.json()['url']
            url=await run_in_threadpool(checkout)
            if urlparse(url).scheme!='https' or urlparse(url).hostname!='checkout.stripe.com': raise ValueError('Unexpected checkout address.')
            return RedirectResponse(url,303)
        raise ValueError('This payment method is not configured yet.')
    except sqlite3.IntegrityError: return flash(request,'That reference already exists. Contact the school office if needed.')
    except (ValueError,UnicodeError) as e: return flash(request,str(e))
    except (requests.RequestException,KeyError): return flash(request,'Online card checkout is temporarily unavailable. Please try again later.')
def valid_sig(raw,header):
    try:
        parts=[p.split('=',1) for p in header.split(',')]; ts=next(v for k,v in parts if k=='t'); sigs=[v for k,v in parts if k=='v1']; expected=hmac.new(WEBHOOK.encode(),ts.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        return bool(WEBHOOK) and abs(time.time()-int(ts))<=300 and any(hmac.compare_digest(expected,s) for s in sigs)
    except (ValueError,StopIteration): return False
async def webhook(request):
    raw=await request.body()
    if len(raw)>1024*1024 or not valid_sig(raw,request.headers.get('stripe-signature','')): return PlainTextResponse('Invalid signature',400)
    try: event=json.loads(raw); obj=event['data']['object']
    except (ValueError,KeyError,TypeError): return PlainTextResponse('Invalid event',400)
    if not (TEST_MODE or LIVE_MODE) or event.get('livemode') is not LIVE_MODE: return PlainTextResponse('Mode mismatch',400)
    if event.get('type') in ('checkout.session.completed','checkout.session.async_payment_succeeded') and obj.get('metadata',{}).get('campaign')==CAMPAIGN and obj.get('payment_status')=='paid' and obj.get('currency')=='usd' and obj.get('mode')=='payment':
        cents=obj.get('amount_total'); details=obj.get('customer_details') or {}
        if isinstance(cents,int) and 100<=cents<=5000000 and obj.get('id','').startswith('cs_'):
            with db() as c:
                c.execute('INSERT OR IGNORE INTO donations(method,amount,name,email,reference,status,created) VALUES(?,?,?,?,?,?,?)',('stripe',cents,details.get('name') or '',details.get('email') or '',obj['id'],'confirmed',now()))
                donation_id=c.execute('SELECT id FROM donations WHERE method=? AND reference=?',('stripe',obj['id'])).fetchone()[0]
            # Card receipts are handled by the payment provider's receipt settings.
    return PlainTextResponse('OK')
def authorized(request):
    if len(ADMIN)<16 or not (SECURE or LOCAL): return False
    try:
        scheme,encoded=request.headers.get('authorization','').split(' ',1); user,password=base64.b64decode(encoded).decode().split(':',1)
        return scheme.lower()=='basic' and hmac.compare_digest(user,'admin') and hmac.compare_digest(password,ADMIN)
    except (ValueError,UnicodeError): return False
def challenge(): return PlainTextResponse('Administrator access required. Configure a strong ADMIN_PASSWORD.',401,headers={'WWW-Authenticate':'Basic realm="Madinatul Uloom Donations"','Cache-Control':'no-store'})
async def admin(request):
    if not authorized(request): return challenge()
    with db() as c:
        rows=c.execute('SELECT donations.*,receipts.status AS receipt_status FROM donations LEFT JOIN receipts ON receipts.donation_id=donations.id ORDER BY donations.id DESC').fetchall(); raised=total(c)
    return page(request,'admin.html',rows=rows,raised=money(raised),goal_label=f'${GOAL/100:,.0f}',pending=sum(r['status']=='pending' for r in rows),smtp_ready=SMTP_READY,money=money,notice=request.query_params.get('notice','')[:200],testmode=TEST_MODE)
async def admin_change(request):
    if not authorized(request): return challenge()
    try:
        f=await fields(request); action=f.get('action'); send_id=None
        with db() as c:
            if action in ('confirm','reject'):
                c.execute("UPDATE donations SET status=? WHERE id=? AND method='zelle' AND status='pending'",('confirmed' if action=='confirm' else 'rejected',int(f['id'])))
            elif action=='receipt':
                send_id=int(f['id']); email=f.get('email','').strip()
                if not valid_email(email): raise ValueError('Enter a valid donor email.')
                if not c.execute("UPDATE donations SET email=? WHERE id=? AND status='confirmed' AND method IN ('cash','check') AND NOT EXISTS(SELECT 1 FROM receipts WHERE donation_id=? AND status IN ('sent','sending'))",(email,send_id,send_id)).rowcount: raise ValueError('Receipt already sent or not eligible.')
                c.execute("UPDATE receipts SET status='pending' WHERE donation_id=? AND status='review'",(send_id,))
            elif action=='reverse': c.execute("UPDATE donations SET status='reversed' WHERE id=? AND status='confirmed'",(int(f['id']),))
            elif action=='offline':
                method=f.get('method'); name=f.get('name','').strip(); ref=f.get('reference','').strip(); email=f.get('email','').strip()
                if email and not valid_email(email): raise ValueError('Invalid donor email.')
                if method not in ('cash','check','zelle') or not ref or len(ref)>100 or len(name)>100: raise ValueError('Enter a unique verified reference and valid method.')
                record_id=c.execute('INSERT INTO donations(method,amount,name,email,reference,status,created) VALUES(?,?,?,?,?,?,?)',(method,amount(f.get('amount')),name,email,ref,'confirmed',now())).lastrowid
                if method!='zelle': send_id=record_id
            else: raise ValueError('Invalid action.')
        notice='Record updated.'
        if send_id is not None: notice+=' Receipt: '+await run_in_threadpool(deliver_receipt,send_id)+'.'
    except (ValueError,KeyError,sqlite3.IntegrityError) as e: notice='Unable to update; check amount, reference and record.'
    return RedirectResponse('/admin?notice='+requests.utils.quote(notice),303)
def safe_cell(v):
    s=str(v); return "'"+s if s.lstrip().startswith(('=','+','-','@')) or s.startswith(('\t','\r','\n')) else s
async def export(request):
    if not authorized(request): return challenge()
    output=io.StringIO(); writer=csv.writer(output); writer.writerow(['ID','Method','Amount USD','Name','Email','Reference','Status','Recorded UTC'])
    with db() as c:
        for r in c.execute('SELECT * FROM donations ORDER BY id'):
            writer.writerow([safe_cell(v) for v in (r['id'],r['method'],f"{r['amount']/100:.2f}",r['name'],r['email'],r['reference'],r['status'],r['created'])])
    return Response(output.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename=donations.csv','Cache-Control':'no-store'})
app=Starlette(routes=[Route('/',home),Route('/donate',donate,methods=['POST']),Route('/stripe/webhook',webhook,methods=['POST']),Route('/admin',admin),Route('/admin/change',admin_change,methods=['POST']),Route('/admin/export.csv',export),Mount('/static',StaticFiles(directory=ROOT/'static'))])
@app.middleware('http')
async def headers(request,call_next):
    response=await call_next(request); response.headers['X-Robots-Tag']='noindex, nofollow'; response.headers['X-Content-Type-Options']='nosniff'; response.headers['X-Frame-Options']='DENY'; response.headers['Referrer-Policy']='no-referrer'; response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self' https://checkout.stripe.com"; return response
