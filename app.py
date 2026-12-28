import re
import json
import os
import redis
import sqlite3
from flask import Flask,request,redirect, jsonify,send_file
from datetime import datetime,timezone,timedelta
import io
import segno

#there are main three tables one is urls, second one is clicks which
#has a forign key which points to the id in the url table

app = Flask(__name__)

DB_FILE = "urls.db"
ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
RESERVED={"shorten","stats","qr"}
ALIAS_PATTERN = re.compile(r"[A-Za-z0-9]{3,30}")

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
CACHE_TTL =300
SHORTEN_LIMIT = 5
SHORTEN_WINDOW = 60


cache = redis.Redis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=1,
    socket_timeout=1,
)
def cache_get(code):
    try:
        val=cache.get("url:"+code)
        if val is not None:
            return json.loads(val)#turnns back into dict
    except redis.RedisError:
        return None
    return None

def cache_set(code,data):
    ttl = CACHE_TTL

    if data["expires_at"] is not None:
        remain=(datetime.fromisoformat(data["expires_at"])-datetime.now(timezone.utc)).total_seconds()
        if remain<=0:
            return 
        ttl= min(ttl,max(1,int(remain)))
    
    try:
        cache.setex("url:"+code,ttl,json.dumps(data))
    except redis.RedisError:
        pass#means the ignore the error and run the code 


def cache_limit(name,limit,window):
    key =f"rl:{name}:{request.remote_addr}"
    try:
        pipe = cache.pipeline()# created pipeline for the simulatous requests
        pipe.incr(key)
        pipe.expire(key,window, nx=True)# by usinf nx= ture is does not reset the couter after every request
        pipe.ttl(key)# returns the time left
        count, _, ttl = pipe.execute()
    except redis.RedisError:
        return True, 0# this is fail open
    
    if count >limit:
        return False,max(ttl,1)
    
    return True,0

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("""PRAGMA foreign_keys = ON""")
    conn.commit()
    return conn

def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS urls(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            long_url TEXT NOT NULL,
            short_code TEXT UNIQUE
        )
        """)
    conn.commit()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS clicks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url_id INTEGER NOT NULL REFERENCES urls(id),
            clicked_at TEXT NOT NULL,
            ip TEXT,
            user_agent TEXT,
            referrer TEXT
            )
        """)
    conn.commit()
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_clicks_url_id ON clicks(url_id)"
    )
    try :
        conn.execute("ALTER TABLE urls ADD COLUMN expires_at TEXT")
    except sqlite3.OperationalError:
        pass


    conn.commit()
    conn.close()

# bas formula hai
def encode(num):
    if(num==0):
        return ALPHABET[0]
    result = ""
    while(num>0):
        remainder = num%62
        num=num//62
        result= ALPHABET[remainder]+result
    return result

#short code banane ke liye
@app.route("/shorten",methods=["POST"])
def shorten():
    allowed, retry_after = cache_limit("shorten", SHORTEN_LIMIT,SHORTEN_WINDOW)
    if not allowed:
        response = jsonify({"error":"too many requests, bass kar bhaiii"})
        response.status_code = 429
        response.headers["Retry-After"]= str(retry_after)
        return response

    data = request.get_json(silent=True) or {}
    long_url=data["long_url"]
    alias=data.get("alias")
    expires_in=data.get("expires_in")

    #for validation of alias
    if alias is not None:

        #it must be text 
        if not isinstance(alias,str):
            return jsonify({"error":"aias must be string"})

        if not ALIAS_PATTERN.fullmatch(alias):
            return jsonify({"error":"it must be valid"})

        if alias.lower() in RESERVED:
            return jsonify({"error":"it must not be shorten ans stats since they are in routes"})

    #for expiry 
    expires_at=None
    if expires_in is not None:


        #it must be number
        if not isinstance(expires_in,int):
            return jsonify({"error":"time must be in number"})

        #in python true and false is also number
        if isinstance(expires_in,bool):
            return jsonify({"error":"ime must be in number"})

        #also it must not be zero:
        if expires_in<=0:
            return jsonify({"error":"it must be non zero and positive"})
        
        now=datetime.now(timezone.utc)
        expire_time = now + timedelta(seconds=expires_in)
        expires_at = expire_time.isoformat()
    



    conn =get_db()
    
    if alias:

        #it must not be used earlier
        try:
            conn.execute("INSERT INTO urls (long_url,short_code, expires_at) VALUES (?,?,?)",(long_url,alias,expires_at))
            conn.commit()
        except sqlite3.IntegrityError:
            conn.close()
            return jsonify({"error":"alredy taken"})

        code = alias

    else:
        #here we use the custom code but still that must be same with the pervious alias taken
        while True:
            cur = conn.execute(
                "INSERT INTO urls (long_url, expires_at) VALUES (?, ?)",
                (long_url, expires_at),
            )
            new_id=cur.lastrowid
            code =encode(new_id)
            try:
                conn.execute("UPDATE urls SET short_code = ? WHERE id = ?", (code, new_id))
                conn.commit()
                break
            except sqlite3.IntegrityError:
                conn.execute("DELETE FROM urls WHERE id = ?",(new_id,))
                conn.commit()


    conn.close()

    return jsonify({"short_url": request.host_url + code,"expires_at":expires_at}), 201


@app.route("/qr/<code>")
def qr(code):
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM urls WHERE short_code = ?", (code,)
    ).fetchone()
    conn.close()

    if row is None:
        return jsonify({"error": "Short link not found"}), 404

    url = request.host_url + code

    buf = io.BytesIO()
    q = segno.make(url, error="m")
    q.save(buf, kind="png", scale=10, border=4)
    buf.seek(0)

    res = send_file(buf, mimetype="image/png")
    res.headers["Cache-Control"] = "public, max-age=86400"
    return res
        


    
# website par jane ke liye using short code
@app.route("/<code>")
def go(code):
    conn = get_db()

    data = cache_get(code)
    cache_status = "HIT"

    if data is None:# cache miss ho gaya
        cache_status = "MISS"
        row = conn.execute(
            "SELECT id, long_url, expires_at FROM urls WHERE short_code = ?", (code,)
        ).fetchone()

        if row is None:
            conn.close()
            return jsonify({"error": "Short link not found"}), 404

        data = dict(row)
        cache_set(code, data)# add that in caccche

    # since now data has value it checks expiry in both conditions 
    if data["expires_at"] is not None:
        if datetime.fromisoformat(data["expires_at"]) <= datetime.now(timezone.utc):
            conn.close()
            return jsonify({"error": "This link has expired"}), 410

    conn.execute(
        "INSERT INTO clicks (url_id, clicked_at, ip, user_agent, referrer) VALUES (?, ?, ?, ?, ?)",
        (
            data["id"],
            datetime.now(timezone.utc).isoformat(),
            request.remote_addr,
            request.headers.get("User-Agent"),
            request.headers.get("Referer"),
        ),
    )
    conn.commit()
    conn.close()

    response = redirect(data["long_url"], code=302)
    response.headers["X-Cache"] = cache_status         #hits and misses
    return response

# ye sab status check karne ke liye
@app.route("/stats/<code>")
def stats(code):
    conn = get_db()
    row =conn.execute(
        "SELECT id,long_url,expires_at FROM urls where short_code=?",(code,)
    ).fetchone()
    if row is None:
        conn.close()
        return jsonify({"error": "this short link not found"})

    url_id= row["id"];

    total=conn.execute(
        "SELECT COUNT(*) FROM clicks WHERE url_id = ?",(url_id,)
        ).fetchone()[0]

    per_day = conn.execute(
        """SELECT substr(clicked_at, 1, 10) AS day, COUNT(*) AS clicks
           FROM clicks WHERE url_id = ?
           GROUP BY day ORDER BY day""",
        (url_id,),
    ).fetchall()

    recent = conn.execute(
        """SELECT clicked_at, ip, user_agent, referrer
           FROM clicks WHERE url_id = ?
           ORDER BY id DESC LIMIT 10""",
        (url_id,),
    ).fetchall()
    conn.close()
    per_day_list = []
    for r in per_day:
        per_day_list.append(dict(r))

    recent_list = []
    for r in recent:
        recent_list.append(dict(r))

    return jsonify({
        "long_url": row["long_url"],
        "total_clicks": total,
        "expires_at": row["expires_at"],
        "clicks_per_day": per_day_list,
        "recent_clicks": recent_list,
    })


init_db()
if __name__ == "__main__":
    app.run(debug=True)