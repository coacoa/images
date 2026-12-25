#!/usr/bin/env python3
"""RSSカスタム生成器: feeds.json + article_ratings.json -> feed.xml

GitHub Pagesの静的HTMLは他サイトのRSSをCORSで読めないことが多い。
確実な生成はこのスクリプトをelsa/x1yogajunk側（またはGitHub Actions）で回す。
HTML側(rss-custom.html)は司令塔: フィード登録とfeeds.json書き出し、good/bad確認。

使い方:
  python3 rss_custom_gen.py --feeds feeds.json --ratings article_ratings.json --out feed.xml
  python3 rss_custom_gen.py --feeds https://coacoa.github.io/images/html/feeds.json --ratings article_ratings.json --out feed.xml
  python3 rss_custom_gen.py --selftest

feeds.json形式: {"feeds":[{"name":"gihyo","url":"https://..."}], "refusal":["拒否語の例"]}
article_ratings.json形式: [{"title":"...","rating":"good|bad","score":2|9,"source":"...","at":"..."}]
除外条件: bad(score>=6 または rating=bad)と完全一致するタイトル / refusal語を含むタイトル。
公開リポジトリには article_ratings.json 生データを置かないこと（好みと時刻が公開される）。
代わりに rss-custom.html で bad タイトルだけを SHA-256 ハッシュ化した bad_hashes.json を書き出し、
--bad-hashes で渡す。タイトル文字列そのものはリポジトリに残らない。
"""
import argparse, hashlib, json, re, sys, urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

UA = {"User-Agent": "mini-net rss-custom-gen/1.0"}

def load_json(src):
    if src.startswith(("http://", "https://")):
        with urllib.request.urlopen(urllib.request.Request(src, headers=UA), timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    with open(src, encoding="utf-8") as f:
        return json.load(f)

def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        return r.read()

def resolve_youtube_url(url, fetcher=fetch):
    """YouTubeチャンネルURLを公式RSS URLに変換する。変換不要ならそのまま返す。
    channel/UC… と再生リストはURLだけで変換でき、@ハンドル等はページを取得して
    チャンネルIDを取り出す（ブラウザ側ではCORSでできないので生成側でやる）。"""
    if "youtube.com" not in url or "feeds/videos.xml" in url:
        return url
    m = re.search(r"youtube\.com/channel/(UC[\w-]+)", url)
    if m:
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={m.group(1)}"
    m = re.search(r"[?&]list=((?:PL|UU|OL)[\w-]+)", url)
    if m:
        return f"https://www.youtube.com/feeds/videos.xml?playlist_id={m.group(1)}"
    if re.search(r"youtube\.com/(@[\w.-]+|c/[\w.-]+|user/[\w.-]+)", url):
        page = fetcher(url).decode("utf-8", "ignore")
        m = (re.search(r'rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]+)"', page)
             or re.search(r'"externalId":"(UC[\w-]+)"', page)
             or re.search(r"channel_id=(UC[\w-]+)", page))
        if not m:
            raise ValueError("YouTubeページからチャンネルIDを取り出せませんでした")
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={m.group(1)}"
    return url

def local(tag):
    return tag.rsplit("}", 1)[-1]

def parse_feed(data, source_name):
    """RSS 2.0 と Atom の両方から item dict のリストを返す。"""
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        d = {"title": "", "link": "", "description": "", "pubDate": "", "guid": "", "source": source_name}
        for c in el:
            t = local(c.tag)
            if t == "title":
                d["title"] = (c.text or "").strip()
            elif t == "link":
                d["link"] = (c.text or "").strip() or c.get("href", "")
            elif t in ("description", "summary", "content"):
                if not d["description"]:
                    d["description"] = (c.text or "").strip()
            elif t in ("pubDate", "published", "updated", "date"):
                if not d["pubDate"]:
                    d["pubDate"] = (c.text or "").strip()
            elif t in ("guid", "id"):
                d["guid"] = (c.text or "").strip()
        if not d["description"]:
            for c in el.iter():
                if local(c.tag) == "description" and (c.text or "").strip():
                    d["description"] = c.text.strip(); break
        if re.match(r"\d{4}-\d{2}-\d{2}T", d["pubDate"]):
            try:
                dt = datetime.fromisoformat(d["pubDate"].replace("Z", "+00:00"))
                if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
                d["pubDate"] = format_datetime(dt.astimezone(timezone.utc), usegmt=True)
            except ValueError:
                pass
        if d["title"]:
            if not d["guid"]:
                d["guid"] = d["link"] or d["title"]
            items.append(d)
    return items

def bad_titles(ratings):
    out = set()
    for r in ratings if isinstance(ratings, list) else []:
        if not isinstance(r, dict) or not r.get("title"):
            continue
        sc = r.get("score")
        if (isinstance(sc, (int, float)) and sc >= 6) or r.get("rating") == "bad":
            out.add(r["title"].strip())
    return out

def title_hash(title):
    return hashlib.sha256(title.strip().encode("utf-8")).hexdigest()

def filter_items(items, bad, refusal, bad_hash_set=None):
    bad_hash_set = bad_hash_set or set()
    kept, dropped = [], []
    for it in items:
        if it["title"].strip() in bad or title_hash(it["title"]) in bad_hash_set:
            dropped.append((it, "bad評価と一致"))
        elif any(w and w in it["title"] for w in refusal):
            dropped.append((it, "拒否語を含む"))
        else:
            kept.append(it)
    return kept, dropped

def build_rss(items, title="mini-net custom"):
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<rss version="2.0"><channel>',
             f"<title>{escape(title)}</title><link>about:blank</link>"
             "<description>good/badと拒否語で絞ったカスタムRSS</description>"]
    for it in items:
        parts.append("<item>"
                     f"<title>{escape(it['title'])}</title>"
                     f"<link>{escape(it['link'])}</link>"
                     f"<guid isPermaLink=\"false\">{escape(it['guid'])}</guid>"
                     + (f"<pubDate>{escape(it['pubDate'])}</pubDate>" if it["pubDate"] else "")
                     + f"<description>{escape(it['description'])}</description>"
                     f"<category>{escape(it['source'])}</category></item>")
    parts.append("</channel></rss>")
    return "\n".join(parts)

def generate(feeds_doc, ratings, fetcher=fetch, bad_hash_set=None):
    feeds = feeds_doc.get("feeds", []) if isinstance(feeds_doc, dict) else feeds_doc
    refusal = feeds_doc.get("refusal", []) if isinstance(feeds_doc, dict) else []
    bad = bad_titles(ratings)
    all_items, report = [], []
    for f in feeds:
        name, url = f.get("name", ""), f.get("url", "")
        try:
            resolved = resolve_youtube_url(url, fetcher)
            if resolved != url:
                report.append(f"変換 {name}: {url} -> {resolved}")
                url = resolved
            items = parse_feed(fetcher(url), name)
            all_items += items
            report.append(f"OK {name}: {len(items)}件 {url}")
        except Exception as e:  # 失敗は黙らず必ず報告する
            report.append(f"NG {name}: {type(e).__name__}: {e} {url}")
    kept, dropped = filter_items(all_items, bad, refusal, bad_hash_set)
    report.append(f"合計 {len(all_items)}件 -> 採用 {len(kept)}件 / 除外 {len(dropped)}件")
    for it, why in dropped:
        report.append(f"  除外[{why}] {it['title']}")
    return build_rss(kept), report, kept

SAMPLE_RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>s</title>
<item><title>Good &amp; News</title><link>https://example.com/1</link><description>d1</description><pubDate>Sun, 20 Dec 2026 00:00:00 GMT</pubDate></item>
<item><title>Bad Title</title><link>https://example.com/2</link></item>
<item><title>xx\xe3\x82\xb5\xe3\x83\xb3\xe3\x83\x97\xe3\x83\xab\xe6\x8b\x92\xe5\x90\xa6\xe8\xaa\x9exx</title><link>https://example.com/3</link></item>
</channel></rss>"""
SAMPLE_ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>a</title>
<entry><title>Atom Item</title><link href="https://example.com/a"/><summary>sa</summary><updated>2026-12-20T00:00:00Z</updated></entry></feed>"""

def selftest():
    feeds = {"feeds": [{"name": "s", "url": "mem://rss"}, {"name": "a", "url": "mem://atom"},
                       {"name": "x", "url": "mem://broken"}],
             "refusal": ["サンプル拒否語"]}
    ratings = [{"title": "Bad Title", "rating": "bad", "score": 9},
               {"title": "Good & News", "rating": "good", "score": 2}]
    def fake(url):
        if url.endswith("rss"): return SAMPLE_RSS
        if url.endswith("atom"): return SAMPLE_ATOM
        raise OSError("simulated fetch failure")
    xml, report, kept = generate(feeds, ratings, fetcher=fake)
    titles = [i["title"] for i in kept]
    assert titles == ["Good & News", "Atom Item"], titles
    # bad_hashes 経由でも同じ除外になる（生タイトルを公開しない形）
    xml2, report2, kept2 = generate(feeds, [], fetcher=fake,
                                    bad_hash_set={title_hash("Bad Title")})
    assert [i["title"] for i in kept2] == titles, kept2
    ET.fromstring(xml)  # 生成RSSがXMLとして壊れていない
    assert "Good &amp; News" in xml
    assert any(r.startswith("NG x") for r in report), report  # 失敗が見える
    # YouTubeチャンネルURL -> 公式RSS変換
    assert resolve_youtube_url("https://www.youtube.com/channel/UCabc123_-XYZ") == \
        "https://www.youtube.com/feeds/videos.xml?channel_id=UCabc123_-XYZ"
    assert resolve_youtube_url("https://www.youtube.com/playlist?list=PLabc123") == \
        "https://www.youtube.com/feeds/videos.xml?playlist_id=PLabc123"
    page = b'<link rel="canonical" href="https://www.youtube.com/channel/UChandle123">'
    assert resolve_youtube_url("https://www.youtube.com/@somehandle",
                                fetcher=lambda u: page) == \
        "https://www.youtube.com/feeds/videos.xml?channel_id=UChandle123"
    yt = parse_feed(b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
                    b'xmlns:media="http://search.yahoo.com/mrss/"><entry><title>YT Video</title>'
                    b'<link href="https://www.youtube.com/watch?v=abc"/><published>2026-12-25T01:00:00+00:00</published>'
                    b'<media:group><media:description>video desc</media:description></media:group></entry></feed>', "yt")
    assert yt[0]["description"] == "video desc", yt
    assert yt[0]["pubDate"].endswith("GMT") and "25 Dec 2026" in yt[0]["pubDate"], yt
    assert resolve_youtube_url("https://example.com/feed.xml") == "https://example.com/feed.xml"
    print("\n".join(report))
    print("SELFTEST PASS")

def load_or_die(src, what):
    try:
        return load_json(src)
    except FileNotFoundError:
        print(f"NG {what} が見つかりません: {src}\n"
              "   feeds.json は rss-custom.html の「feeds.json ダウンロード」で書き出し、"
              "このスクリプトと同じフォルダに置いてください。\n"
              "   article_ratings.json は通常 ~/mininet/var/article_ratings.json です"
              "（無ければ --ratings を省略できます）。", file=sys.stderr)
        sys.exit(2)
    except json.JSONDecodeError as e:
        print(f"NG {what} のJSONが壊れています: {src} ({e})", file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        print(f"NG {what} を読めません: {src} ({type(e).__name__}: {e})", file=sys.stderr)
        sys.exit(2)

if __name__ == "__main__":
    ap = argparse.ArgumentParser(
        description="feeds.json + article_ratings.json から、bad評価と拒否語を除いた feed.xml を作ります。",
        epilog="手順: 1) rss-custom.html でフィード登録し feeds.json をダウンロード、"
               "このスクリプトと同じフォルダに置く。"
               " 2) python3 rss_custom_gen.py --feeds feeds.json "
               "--ratings ~/mininet/var/article_ratings.json --out feed.xml"
               " 3) できた feed.xml を GitHub Pages に置き、そのURLを mini-net voice のRSS設定に登録する。"
               " まず試すだけなら --selftest。")
    ap.add_argument("--feeds", help="feeds.json のパスまたはURL（rss-custom.htmlで書き出したもの）")
    ap.add_argument("--ratings", help="article_ratings.json のパス（通常 ~/mininet/var/article_ratings.json、省略可。無ければ警告して続行）")
    ap.add_argument("--bad-hashes", help="bad_hashes.json のパス（公開リポジトリ用。無ければ警告して続行）")
    ap.add_argument("--out", default="feed.xml", help="出力先（既定 feed.xml）")
    ap.add_argument("--selftest", action="store_true", help="ネットなしで動作確認だけする")
    a = ap.parse_args()
    if a.selftest:
        selftest(); sys.exit(0)
    if not a.feeds:
        ap.error("--feeds が必要です（または --selftest）。使い方は --help")
    ratings = []
    if a.ratings:
        try:
            ratings = load_json(a.ratings)
        except FileNotFoundError:
            print(f"注意: {a.ratings} が無いので bad 除外なしで続行します", file=sys.stderr)
        except Exception as e:
            print(f"NG article_ratings.json を読めません: {a.ratings} ({type(e).__name__}: {e})", file=sys.stderr)
            sys.exit(2)
    bad_hash_set = set()
    if a.bad_hashes:
        try:
            doc = load_json(a.bad_hashes)
            bad_hash_set = set(doc.get("bad_hashes", []) if isinstance(doc, dict) else doc)
        except FileNotFoundError:
            print(f"注意: {a.bad_hashes} が無いので bad ハッシュ除外なしで続行します", file=sys.stderr)
        except Exception as e:
            print(f"NG bad_hashes.json を読めません: {a.bad_hashes} ({type(e).__name__}: {e})", file=sys.stderr)
            sys.exit(2)
    xml, report, kept = generate(load_or_die(a.feeds, "feeds.json"), ratings,
                                 bad_hash_set=bad_hash_set)
    print("\n".join(report))
    if not kept:
        print("採用0件のため feed.xml は書きません", file=sys.stderr); sys.exit(1)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(xml)
    print(f"{a.out} に {len(kept)}件 書きました")
