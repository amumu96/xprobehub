"""Fetch image tags from Alibaba Cloud ACR and generate a static HTML page."""

import json
import os
import sys
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

from alibabacloud_cr20181201.client import Client
from alibabacloud_cr20181201 import models as cr_models
from alibabacloud_tea_openapi import models as open_api_models

REPO_NAME = "xinference-prod"
REPO_NAMESPACE = "xinference-prod"
REGISTRY_PUBLIC_URL = "xinference-prod-registry.cn-hangzhou.cr.aliyuncs.com/xinference-prod/xinference-prod"
SITE_DIR = Path(__file__).parent / "site"


def create_client() -> Client:
    access_key_id = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID")
    access_key_secret = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
    region_id = os.environ.get("ACR_REGION_ID", "cn-hangzhou")

    if not access_key_id or not access_key_secret:
        print("Error: ALIBABA_CLOUD_ACCESS_KEY_ID and ALIBABA_CLOUD_ACCESS_KEY_SECRET must be set")
        sys.exit(1)

    config = open_api_models.Config(
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        region_id=region_id,
    )
    return Client(config)


def fetch_all_tags(client: Client, instance_id: str, repo_id: str) -> list[dict]:
    all_tags = []
    page_no = 1
    page_size = 100

    while True:
        request = cr_models.ListRepoTagRequest(
            instance_id=instance_id,
            repo_id=repo_id,
            page_no=page_no,
            page_size=page_size,
        )
        response = client.list_repo_tag(request)
        body = response.body

        if not body.is_success:
            print(f"API error on page {page_no}: code={body.code}")
            sys.exit(1)

        images = body.images or []
        all_tags.extend(images)

        if len(all_tags) >= body.total_count:
            break
        page_no += 1

    return all_tags


REGISTRY_HOST = "xinference-prod-registry.cn-hangzhou.cr.aliyuncs.com"
REPO_PATH = "xinference-prod/xinference-prod"


AUTH_REALM = "https://dockerauth.cn-hangzhou.aliyuncs.com/auth"
AUTH_SERVICE = "registry.aliyuncs.com:cn-hangzhou:china:"


def get_bearer_token(client: Client, instance_id: str) -> str:
    """Get a Bearer token for the OCI Distribution API."""
    import base64

    # Step 1: get temp credentials from ACR
    request = cr_models.GetAuthorizationTokenRequest(instance_id=instance_id)
    response = client.get_authorization_token(request)
    body = response.body
    if not body.is_success:
        print(f"Failed to get auth token: {body.code}")
        sys.exit(1)
    basic_b64 = base64.b64encode(
        f"{body.temp_username}:{body.authorization_token}".encode()
    ).decode()

    # Step 2: exchange for Bearer token
    params = urllib.parse.urlencode({
        "service": f"{AUTH_SERVICE}{instance_id}",
        "scope": f"repository:{REPO_PATH}:pull",
    })
    url = f"{AUTH_REALM}?{params}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Basic {basic_b64}",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read())
    return data["token"]


def fetch_manifest_arch(bearer_token: str, tag: str) -> tuple[str, str]:
    """Fetch image manifest and extract OS/Architecture.

    Returns (os, architecture) tuple, e.g. ('linux', 'amd64').
    Falls back to ('-', '-') on any error.
    """
    url = f"https://{REGISTRY_HOST}/v2/{REPO_PATH}/manifests/{tag}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/vnd.oci.image.index.v1+json, "
                  "application/vnd.docker.distribution.manifest.list.v2+json, "
                  "application/vnd.oci.image.manifest.v1+json, "
                  "application/vnd.docker.distribution.manifest.v2+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        print(f"  Warning: manifest fetch failed for {tag}: {e}")
        return "-", "-"

    manifests = data.get("manifests")

    # Multi-arch index (OCI Image Index or Docker Manifest List)
    if manifests:
        platforms = []
        for m in manifests:
            p = m.get("platform", {})
            os_val = p.get("os", "")
            arch_val = p.get("architecture", "")
            if os_val and arch_val:
                platforms.append(f"{os_val}/{arch_val}")
        if platforms:
            return ", ".join(sorted(set(platforms))), ""

    # Single manifest — look for config blob with architecture/os
    config = data.get("config", {})
    config_digest = config.get("digest", "")
    if config_digest:
        try:
            blob_url = f"https://{REGISTRY_HOST}/v2/{REPO_PATH}/blobs/{config_digest}"
            blob_req = urllib.request.Request(blob_url, headers={
                "Authorization": f"Bearer {bearer_token}",
            })
            with urllib.request.urlopen(blob_req, timeout=15) as blob_resp:
                config_data = json.loads(blob_resp.read())
            os_val = config_data.get("os", "-")
            arch_val = config_data.get("architecture", "-")
            return os_val, arch_val
        except Exception as e:
            print(f"  Warning: config blob fetch failed for {tag}: {e}")

    return "-", "-"


def enrich_tags_with_platform(client: Client, instance_id: str, tags: list[dict]):
    """Fetch OS/ARCH info for each tag via OCI Distribution API."""
    bearer_token = get_bearer_token(client, instance_id)

    total = len(tags)
    for i, tag in enumerate(tags, 1):
        tag_name = tag.tag
        print(f"  [{i}/{total}] Fetching manifest for {tag_name}...")
        os_val, arch_val = fetch_manifest_arch(bearer_token, tag_name)
        tag.os = os_val
        tag.architecture = arch_val


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


BJ_TZ = timezone(timedelta(hours=8))

CATEGORIES = [
    ("nvidia", "NVIDIA"),
    ("ppu", "PPU"),
    ("910b", "Ascend 910B"),
    ("310p", "Ascend 310P"),
    ("dcu", "DCU"),
    ("arm", "ARM"),
]


def classify_tag(tag_name: str) -> str:
    lower = tag_name.lower()
    for keyword, _ in CATEGORIES:
        if keyword in lower:
            return keyword
    return "other"


def format_timestamp(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone(BJ_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def relative_time(ts_ms: int) -> str:
    if not ts_ms:
        return "-"
    now = datetime.now(BJ_TZ)
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone(BJ_TZ)
    diff = now - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return "刚刚"
    elif seconds < 3600:
        return f"{seconds // 60} 分钟前"
    elif seconds < 86400:
        return f"{seconds // 3600} 小时前"
    elif seconds < 2592000:
        return f"{seconds // 86400} 天前"
    else:
        return format_timestamp(ts_ms)


def _render_card(tag) -> str:
    size_str = format_size(tag.image_size) if tag.image_size else "-"
    digest_short = tag.digest[:19] + "..." if tag.digest and len(tag.digest) > 19 else (tag.digest or "-")
    push_time = relative_time(tag.image_create)
    push_time_title = format_timestamp(tag.image_create) if tag.image_create else ""
    pull_cmd = f"docker pull {REGISTRY_PUBLIC_URL}:{tag.tag}"

    # Build platform display
    os_val = getattr(tag, 'os', '-') or '-'
    arch_val = getattr(tag, 'architecture', '') or ''
    if arch_val:
        platform_display = f"{os_val}/{arch_val}"
    elif os_val and os_val != '-':
        platform_display = os_val
    else:
        platform_display = "-"

    return f"""        <div class="tag-card" data-cat="{classify_tag(tag.tag)}" data-ts="{tag.image_create or 0}">
          <div class="card-top">
            <div class="card-tag">{tag.tag}</div>
            <span class="card-time" title="{push_time_title}">推送于 {push_time}</span>
          </div>
          <div class="card-pull">
            <code class="pull-cmd">{pull_cmd}</code>
            <button class="copy-btn" data-cmd="{pull_cmd}" title="复制">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            </button>
          </div>
          <div class="card-meta">
            <div class="card-meta-item"><span class="card-meta-label">摘要</span><span class="card-meta-value" title="{tag.digest or ''}">{digest_short}</span></div>
            <div class="card-meta-item"><span class="card-meta-label">压缩大小</span><span class="card-meta-value">{size_str}</span></div>
            <div class="card-meta-item"><span class="card-meta-label">平台</span><span class="card-meta-value">{platform_display}</span></div>
          </div>
        </div>
"""


def generate_html(tags: list[dict]) -> str:
    tags.sort(key=lambda t: t.image_create or 0, reverse=True)
    now = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")

    cat_counts = {}
    for tag in tags:
        cat = classify_tag(tag.tag)
        cat_counts[cat] = cat_counts.get(cat, 0) + 1

    cards = "".join(_render_card(tag) for tag in tags)

    tab_items = [('<button class="tab active" data-cat="all">全部 '
                  f'<span class="tab-count">{len(tags)}</span></button>')]
    for key, label in CATEGORIES:
        if cat_counts.get(key, 0) > 0:
            tab_items.append(
                f'<button class="tab" data-cat="{key}">{label} '
                f'<span class="tab-count">{cat_counts[key]}</span></button>')
    if cat_counts.get("other", 0) > 0:
        tab_items.append(
            f'<button class="tab" data-cat="other">其他 '
            f'<span class="tab-count">{cat_counts["other"]}</span></button>')
    tabs_html = "\n            ".join(tab_items)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{REPO_NAME} - 镜像版本列表</title>
  <link rel="preconnect" href="https://cdn.jsdelivr.net">
  <link href="https://cdn.jsdelivr.net/npm/geist@1.3.1/dist/fonts/geist-sans/style.min.css" rel="stylesheet">
  <link href="https://cdn.jsdelivr.net/npm/geist@1.3.1/dist/fonts/geist-mono/style.min.css" rel="stylesheet">
  <style>
    :root {{
      --bg: #000000;
      --surface: #0a0a0a;
      --text: #ededed;
      --text-secondary: #888;
      --text-tertiary: #666;
      --accent: #0072f5;
      --develop: #0a72ef;
      --border-shadow: rgba(255,255,255,0.08) 0px 0px 0px 1px;
      --card-shadow: rgba(255,255,255,0.08) 0px 0px 0px 1px, rgba(255,255,255,0.03) 0px 2px 4px;
      --divider: rgba(255,255,255,0.06);
      --fill-hover: rgba(255,255,255,0.04);
      --fill-active: rgba(255,255,255,0.08);
      --fill-elevated: rgba(255,255,255,0.02);
      --copy-hover: rgba(255,255,255,0.12);
      --copy-bg: rgba(255,255,255,0.06);
      --count-bg: rgba(255,255,255,0.06);
      --copy-accent-bg: rgba(0,114,245,0.15);
      --copy-accent-fg: #4d9aff;
    }}
    [data-theme="light"] {{
      --bg: #ffffff;
      --surface: #ffffff;
      --text: #171717;
      --text-secondary: #666;
      --text-tertiary: #888;
      --accent: #0072f5;
      --develop: #0a72ef;
      --border-shadow: rgba(0,0,0,0.08) 0px 0px 0px 1px;
      --card-shadow: rgba(0,0,0,0.08) 0px 0px 0px 1px, rgba(0,0,0,0.04) 0px 2px 4px;
      --divider: rgba(0,0,0,0.06);
      --fill-hover: rgba(0,0,0,0.03);
      --fill-active: rgba(0,0,0,0.06);
      --fill-elevated: rgba(0,0,0,0.01);
      --copy-hover: rgba(0,0,0,0.08);
      --copy-bg: rgba(0,0,0,0.04);
      --count-bg: rgba(0,0,0,0.05);
      --copy-accent-bg: rgba(0,114,245,0.1);
      --copy-accent-fg: #0066dd;
    }}
    * {{ margin: 0; padding: 0; box-sizing: border-box; }}
    html {{ -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }}
    body {{
      font-family: 'Geist Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif;
      font-feature-settings: "liga" 1;
      background: var(--bg); color: var(--text); line-height: 1.5; min-height: 100vh;
      transition: background 0.2s, color 0.2s;
    }}
    .page {{ max-width: 1000px; margin: 0 auto; padding: 64px 32px; position: relative; }}

    .logo {{ height: 48px; margin-bottom: 32px; display: block; }}

    /* Theme toggle */
    .theme-toggle {{
      position: absolute; top: 0; right: 0;
      background: var(--copy-bg); border: none;
      width: 36px; height: 36px; border-radius: 8px;
      cursor: pointer; display: inline-flex; align-items: center; justify-content: center;
      color: var(--text-tertiary); transition: all 0.15s;
    }}
    .theme-toggle:hover {{ background: var(--copy-hover); color: var(--text); }}
    .theme-toggle svg {{ transition: transform 0.3s; }}
    .theme-toggle:active svg {{ transform: rotate(20deg); }}
    .theme-toggle .icon-moon {{ display: none; }}
    [data-theme="light"] .icon-sun {{ display: none; }}
    [data-theme="light"] .icon-moon {{ display: block; }}

    /* Header */
    .header {{ margin-bottom: 48px; }}
    .header-label {{
      font-family: 'Geist Mono', ui-monospace, SFMono-Regular, monospace;
      font-size: 12px; font-weight: 500; text-transform: uppercase;
      letter-spacing: 0.08em; color: var(--develop); margin-bottom: 12px;
    }}
    .header h1 {{
      font-size: 40px; font-weight: 600; line-height: 1.1;
      letter-spacing: -2.0px; color: var(--text); margin-bottom: 8px;
    }}
    .header-desc {{
      font-size: 16px; font-weight: 400; color: var(--text-secondary);
      font-family: 'Geist Mono', ui-monospace, SFMono-Regular, monospace;
      font-size: 13px;
    }}
    .header-desc a {{ color: var(--accent); text-decoration: none; }}
    .header-desc a:hover {{ text-decoration: underline; }}

    /* Meta */
    .meta {{
      display: flex; gap: 32px; margin-bottom: 48px;
      padding: 20px 0; border-top: 1px solid var(--divider);
      border-bottom: 1px solid var(--divider);
    }}
    .meta-stat {{}}
    .meta-stat-value {{
      font-size: 20px; font-weight: 600; letter-spacing: -0.64px;
    }}
    .meta-stat-label {{
      font-size: 13px; color: var(--text-tertiary); margin-top: 2px;
    }}

    /* Tabs */
    .tabs {{
      display: flex; gap: 4px; margin-bottom: 24px;
      padding-bottom: 16px; border-bottom: 1px solid var(--divider);
      flex-wrap: wrap;
    }}
    .tab {{
      background: transparent; border: none; color: var(--text-tertiary);
      font-family: 'Geist Sans', -apple-system, Arial, sans-serif;
      font-size: 14px; font-weight: 500; padding: 6px 14px;
      border-radius: 6px; cursor: pointer; transition: all 0.15s;
      white-space: nowrap;
    }}
    .tab:hover {{ color: var(--text-secondary); background: var(--fill-hover); }}
    .tab.active {{ color: var(--text); background: var(--fill-active); }}
    .tab-count {{
      font-size: 11px; font-weight: 500; color: var(--text-tertiary);
      background: var(--count-bg); padding: 1px 6px;
      border-radius: 9999px; margin-left: 4px;
    }}

    /* Tag cards */
    .tag-list {{ display: flex; flex-direction: column; gap: 12px; }}
    .tag-card {{
      background: var(--surface);
      box-shadow: var(--border-shadow);
      border-radius: 8px; padding: 20px 24px;
      transition: background 0.15s;
    }}
    .tag-card:hover {{ background: var(--fill-elevated); }}
    .tag-card.hidden {{ display: none; }}

    .card-top {{
      display: flex; justify-content: space-between; align-items: baseline;
      margin-bottom: 12px;
    }}
    .card-tag {{
      font-family: 'Geist Mono', ui-monospace, SFMono-Regular, monospace;
      font-size: 16px; font-weight: 600; color: var(--text);
      letter-spacing: -0.32px; word-break: break-all;
    }}
    .card-time {{
      font-size: 13px; color: var(--text-tertiary); white-space: nowrap;
      margin-left: 16px; flex-shrink: 0;
    }}

    /* Pull command bar */
    .card-pull {{
      display: flex; align-items: center; gap: 8px;
      background: var(--fill-hover);
      border-radius: 6px; padding: 8px 12px;
      margin-bottom: 12px;
    }}
    .pull-cmd {{
      font-family: 'Geist Mono', ui-monospace, SFMono-Regular, monospace;
      font-size: 13px; color: var(--text-secondary);
      flex: 1; overflow-x: auto; white-space: nowrap;
    }}
    .copy-btn {{
      background: var(--copy-bg); border: none; color: var(--text-tertiary);
      width: 30px; height: 30px; border-radius: 6px; cursor: pointer;
      display: inline-flex; align-items: center; justify-content: center;
      transition: all 0.15s; flex-shrink: 0;
    }}
    .copy-btn:hover {{ background: var(--copy-hover); color: var(--text); }}
    .copy-btn.copied {{ background: var(--copy-accent-bg); color: var(--copy-accent-fg); }}

    /* Card meta row */
    .card-meta {{
      display: flex; gap: 32px; flex-wrap: wrap;
    }}
    .card-meta-item {{ display: flex; gap: 8px; align-items: center; }}
    .card-meta-label {{
      font-size: 12px; color: var(--text-tertiary);
      text-transform: uppercase; letter-spacing: 0.03em;
    }}
    .card-meta-value {{
      font-family: 'Geist Mono', ui-monospace, SFMono-Regular, monospace;
      font-size: 13px; color: var(--text-secondary);
    }}

    /* Footer */
    .footer {{
      padding-top: 48px; margin-top: 48px;
      border-top: 1px solid var(--divider);
      text-align: center; color: var(--text-tertiary); font-size: 13px;
    }}

    @media (max-width: 768px) {{
      .page {{ padding: 48px 16px; }}
      .header h1 {{ font-size: 28px; letter-spacing: -1.28px; }}
      .meta {{ gap: 24px; }}
      .card-top {{ flex-direction: column; gap: 4px; }}
      .card-time {{ margin-left: 0; }}
    }}
  </style>
</head>
<body>
  <div class="page">
    <button class="theme-toggle" title="切换主题">
      <svg class="icon-sun" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>
      <svg class="icon-moon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>
    </button>
    <div class="header">
      <img class="logo" src="logo.png" alt="XProbe">
      <div class="header-label">容器镜像服务</div>
      <h1>{REPO_NAME}</h1>
    </div>

    <div class="meta">
      <div class="meta-stat">
        <div class="meta-stat-value">{len(tags)}</div>
        <div class="meta-stat-label">版本总数</div>
      </div>
      <div class="meta-stat">
        <div class="meta-stat-value">{tags[0].tag if tags else '-'}</div>
        <div class="meta-stat-label">最新版本</div>
      </div>
      <div class="meta-stat">
        <div class="meta-stat-value">{now}</div>
        <div class="meta-stat-label">最近同步</div>
      </div>
    </div>

    <div class="tabs">
            {tabs_html}
    </div>

    <div class="tag-list">
{cards}    </div>

    <div class="footer">
      数据来源：阿里云容器镜像服务 &middot; 由 GitHub Actions 自动更新
    </div>
  </div>
  <script>
    // Theme toggle
    (function() {{
      const stored = localStorage.getItem('theme');
      if (stored === 'light') document.documentElement.setAttribute('data-theme', 'light');
      else if (stored === 'dark') document.documentElement.removeAttribute('data-theme');
      else if (window.matchMedia('(prefers-color-scheme: light)').matches)
        document.documentElement.setAttribute('data-theme', 'light');
    }})();
    document.querySelector('.theme-toggle').addEventListener('click', function() {{
      const isLight = document.documentElement.getAttribute('data-theme') === 'light';
      if (isLight) {{
        document.documentElement.removeAttribute('data-theme');
        localStorage.setItem('theme', 'dark');
      }} else {{
        document.documentElement.setAttribute('data-theme', 'light');
        localStorage.setItem('theme', 'light');
      }}
    }});

    // Tab filtering
    document.querySelectorAll('.tab').forEach(btn => {{
      btn.addEventListener('click', () => {{
        document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const cat = btn.dataset.cat;
        document.querySelectorAll('.tag-card').forEach(card => {{
          card.classList.toggle('hidden', cat !== 'all' && card.dataset.cat !== cat);
        }});
      }});
    }});

    // Copy button
    document.querySelectorAll('.copy-btn').forEach(btn => {{
      btn.addEventListener('click', () => {{
        navigator.clipboard.writeText(btn.dataset.cmd).then(() => {{
          btn.classList.add('copied');
          setTimeout(() => btn.classList.remove('copied'), 1500);
        }});
      }});
    }});
  </script>
</body>
</html>
"""


def main():
    instance_id = os.environ.get("ACR_INSTANCE_ID")
    repo_id = os.environ.get("ACR_REPO_ID", "crr-hkc8mgcz8o36y1mk")

    if not instance_id:
        print("Error: ACR_INSTANCE_ID must be set")
        sys.exit(1)

    client = create_client()
    tags = fetch_all_tags(client, instance_id, repo_id)
    print(f"Fetched {len(tags)} tags")

    print("Enriching tags with OS/ARCH info...")
    enrich_tags_with_platform(client, instance_id, tags)

    html = generate_html(tags)

    SITE_DIR.mkdir(parents=True, exist_ok=True)
    output = SITE_DIR / "index.html"
    output.write_text(html, encoding="utf-8")
    print(f"Generated {output}")

    logo_src = Path(__file__).parent / "logo.png"
    if logo_src.exists():
        import shutil
        shutil.copy2(logo_src, SITE_DIR / "logo.png")
        print(f"Copied logo to {SITE_DIR / 'logo.png'}")


if __name__ == "__main__":
    main()
