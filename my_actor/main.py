"""Clonify Scraper - Instagram Reel Scraper Actor.

Scrapes Instagram reels data from public profiles and reel URLs.
Uses Apify proxy to avoid rate limiting.
"""

from __future__ import annotations

import re
import json
import random
import asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import httpx
from apify import Actor


INSTAGRAM_GRAPHQL_URL = 'https://www.instagram.com/graphql/query/'
INSTAGRAM_API_URL = 'https://www.instagram.com/api/v1'

USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15',
]


def get_headers(session_id: str | None = None) -> dict:
    """Get request headers with a random user agent."""
    ua = random.choice(USER_AGENTS)
    return {
        'User-Agent': ua,
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9',
        'X-IG-App-ID': '936619743392459',
        'X-Requested-With': 'XMLHttpRequest',
        'X-ASBD-ID': '129477',
        'X-IG-WWW-Claim': '0',
        'X-CSRFToken': 'missing',
        'Sec-Fetch-Site': 'same-origin',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Dest': 'empty',
        'Sec-Ch-Ua-Platform': '"Windows"',
        'Sec-Ch-Ua-Mobile': '?0',
        'Referer': 'https://www.instagram.com/',
        'Origin': 'https://www.instagram.com',
    }


async def get_proxy_url() -> str | None:
    """Get proxy URL from Apify proxy configuration."""
    try:
        proxy_config = await Actor.create_proxy_configuration(
            groups=['RESIDENTIAL'],
        )
        if proxy_config:
            return await proxy_config.new_url()
    except Exception:
        pass

    # Fallback: try without specific group
    try:
        proxy_config = await Actor.create_proxy_configuration()
        if proxy_config:
            return await proxy_config.new_url()
    except Exception:
        pass

    return None


async def create_client(proxy_url: str | None = None) -> httpx.AsyncClient:
    """Create an httpx client, optionally with proxy."""
    kwargs = {
        'timeout': httpx.Timeout(30.0),
        'follow_redirects': True,
        'limits': httpx.Limits(max_connections=5),
        'http2': True,
    }
    if proxy_url:
        kwargs['proxy'] = proxy_url

    return httpx.AsyncClient(**kwargs)


async def make_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict,
    max_retries: int = 3,
    **kwargs,
) -> httpx.Response | None:
    """Make an HTTP request with retry logic and exponential backoff."""
    for attempt in range(max_retries):
        try:
            if method == 'GET':
                response = await client.get(url, headers=headers, **kwargs)
            else:
                response = await client.post(url, headers=headers, **kwargs)

            if response.status_code == 200:
                return response

            if response.status_code == 429:
                wait_time = (2 ** attempt) + random.uniform(1, 3)
                Actor.log.warning(f'Rate limited (429). Retrying in {wait_time:.1f}s (attempt {attempt + 1}/{max_retries})')
                await asyncio.sleep(wait_time)
                # Rotate headers for next attempt
                headers = get_headers()
                continue

            if response.status_code in (401, 403):
                Actor.log.warning(f'Auth error ({response.status_code}) for {url}. Retrying with new session...')
                await asyncio.sleep(random.uniform(2, 5))
                headers = get_headers()
                continue

            Actor.log.warning(f'HTTP {response.status_code} for {url}')
            return response

        except httpx.TimeoutException:
            Actor.log.warning(f'Timeout for {url} (attempt {attempt + 1}/{max_retries})')
            await asyncio.sleep(2)
        except Exception as e:
            Actor.log.warning(f'Request error for {url}: {e} (attempt {attempt + 1}/{max_retries})')
            await asyncio.sleep(2)

    return None


def parse_input_item(item: str) -> dict:
    """Parse a single input item into a type and value."""
    item = item.strip()

    reel_patterns = [
        r'instagram\.com/reel/([A-Za-z0-9_-]+)',
        r'instagram\.com/reels/([A-Za-z0-9_-]+)',
        r'instagram\.com/p/([A-Za-z0-9_-]+)',
    ]
    for pattern in reel_patterns:
        match = re.search(pattern, item)
        if match:
            return {'type': 'reel_url', 'value': match.group(1)}

    profile_match = re.search(r'instagram\.com/([A-Za-z0-9_.]+)/?', item)
    if profile_match:
        username = profile_match.group(1)
        if username not in ('p', 'reel', 'reels', 'explore', 'accounts', 'stories'):
            return {'type': 'username', 'value': username}

    if item.isdigit():
        return {'type': 'user_id', 'value': item}

    return {'type': 'username', 'value': item.lstrip('@')}


def parse_date_filter(date_str: str | None) -> datetime | None:
    """Parse the onlyPostsNewerThan input into a datetime object."""
    if not date_str:
        return None

    relative_match = re.match(r'^(\d+)\s*(minute|hour|day|week|month|year)s?$', date_str)
    if relative_match:
        amount = int(relative_match.group(1))
        unit = relative_match.group(2)
        now = datetime.now(timezone.utc)
        deltas = {
            'minute': timedelta(minutes=amount),
            'hour': timedelta(hours=amount),
            'day': timedelta(days=amount),
            'week': timedelta(weeks=amount),
            'month': timedelta(days=amount * 30),
            'year': timedelta(days=amount * 365),
        }
        return now - deltas.get(unit, timedelta())

    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(date_str, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def extract_hashtags(caption: str) -> list[str]:
    if not caption:
        return []
    return re.findall(r'#(\w+)', caption)


def extract_mentions(caption: str) -> list[str]:
    if not caption:
        return []
    return re.findall(r'@(\w+)', caption)


def parse_reel_data(media: dict, input_url: str) -> dict:
    """Parse a media node from Instagram API into our output format."""
    caption_obj = media.get('caption') or {}
    caption_text = ''
    if isinstance(caption_obj, dict):
        caption_text = caption_obj.get('text', '')
    elif isinstance(caption_obj, str):
        caption_text = caption_obj

    if not caption_text:
        edges = (media.get('edge_media_to_caption', {}) or {}).get('edges', [])
        if edges:
            caption_text = edges[0].get('node', {}).get('text', '')

    owner = media.get('owner', {}) or {}
    user = media.get('user', {}) or {}

    likes_count = (
        media.get('like_count')
        or media.get('edge_media_preview_like', {}).get('count', 0)
        or 0
    )
    comments_count = (
        media.get('comment_count')
        or media.get('edge_media_to_comment', {}).get('count', 0)
        or 0
    )
    shares_count = media.get('reshare_count', 0) or media.get('share_count', 0) or 0

    taken_at = media.get('taken_at') or media.get('taken_at_timestamp')
    timestamp = None
    if taken_at:
        try:
            timestamp = datetime.fromtimestamp(int(taken_at), tz=timezone.utc).isoformat()
        except (ValueError, TypeError, OSError):
            timestamp = None

    images = []
    image_versions = media.get('image_versions2', {})
    if image_versions:
        candidates = image_versions.get('candidates', [])
        for candidate in candidates[:2]:
            url = candidate.get('url', '')
            if url:
                images.append(url)
    if not images:
        display_url = media.get('display_url')
        if display_url:
            images.append(display_url)
        thumbnail = media.get('thumbnail_src')
        if thumbnail:
            images.append(thumbnail)

    video_url = media.get('video_url', '') or ''
    video_versions = media.get('video_versions', [])
    if video_versions and not video_url:
        video_url = video_versions[0].get('url', '')

    video_duration = media.get('video_duration') or media.get('video_duration_in_ms')
    if video_duration and isinstance(video_duration, (int, float)) and video_duration > 1000:
        video_duration = video_duration / 1000

    shortcode = media.get('code') or media.get('shortcode', '')

    dimensions = media.get('dimensions', {}) or {}
    original_height = media.get('original_height') or dimensions.get('height')
    original_width = media.get('original_width') or dimensions.get('width')

    latest_comments = []
    comments_data = media.get('preview_comments', []) or []
    if not comments_data:
        comment_edges = (media.get('edge_media_to_comment', {}) or {}).get('edges', [])
        comments_data = [e.get('node', {}) for e in comment_edges]

    for comment in comments_data[:10]:
        comment_user = comment.get('user', {}) or comment.get('owner', {}) or {}
        latest_comments.append({
            'id': str(comment.get('pk', '') or comment.get('id', '')),
            'text': comment.get('text', ''),
            'ownerUsername': comment_user.get('username', ''),
            'ownerProfilePicUrl': comment_user.get('profile_pic_url', ''),
            'timestamp': (
                datetime.fromtimestamp(int(comment.get('created_at', 0)), tz=timezone.utc).isoformat()
                if comment.get('created_at')
                else None
            ),
            'repliesCount': comment.get('comment_like_count', 0),
            'likesCount': comment.get('comment_like_count', 0),
        })

    music_info = {}
    music_metadata = media.get('music_metadata', {})
    if music_metadata:
        music_info_obj = music_metadata.get('music_info', {}) or {}
        music_asset = music_info_obj.get('music_asset_info', {}) or {}
        music_info = {
            'artist': music_asset.get('display_artist', ''),
            'title': music_asset.get('title', ''),
            'isOriginalAudio': music_asset.get('is_original', False),
        }

    tagged_users = []
    usertags = media.get('usertags', {}) or {}
    tag_list = usertags.get('in', []) or []
    for tag in tag_list:
        tag_user = tag.get('user', {}) or {}
        tagged_users.append(tag_user.get('username', ''))
    tagged_users = [u for u in tagged_users if u]

    product_type = media.get('product_type', media.get('media_type', ''))
    if product_type == 2:
        product_type = 'clips'

    owner_username = owner.get('username', '') or user.get('username', '')
    owner_full_name = owner.get('full_name', '') or user.get('full_name', '')
    owner_id = str(owner.get('pk', '') or owner.get('id', '') or user.get('pk', '') or user.get('pk_id', '') or '')

    return {
        'id': str(media.get('pk', '') or media.get('id', '')),
        'type': 'Video',
        'shortCode': shortcode,
        'caption': caption_text,
        'hashtags': extract_hashtags(caption_text),
        'mentions': extract_mentions(caption_text),
        'url': f'https://www.instagram.com/p/{shortcode}/' if shortcode else '',
        'commentsCount': comments_count,
        'dimensionsHeight': original_height,
        'dimensionsWidth': original_width,
        'images': images,
        'videoUrl': video_url,
        'likesCount': likes_count,
        'sharesCount': shares_count,
        'timestamp': timestamp,
        'ownerFullName': owner_full_name,
        'ownerUsername': owner_username,
        'ownerId': owner_id,
        'productType': product_type if isinstance(product_type, str) else 'clips',
        'videoDuration': video_duration,
        'inputUrl': input_url,
        'firstComment': latest_comments[0]['text'] if latest_comments else '',
        'latestComments': latest_comments,
        'musicInfo': music_info,
        'taggedUsers': tagged_users,
        'isPinned': media.get('timeline_pinned_user_ids', None) is not None or media.get('is_pinned', False),
    }


async def initialize_session(client: httpx.AsyncClient) -> dict:
    """Visit Instagram homepage to get cookies and CSRF token, mimicking a real browser."""
    headers = get_headers()
    try:
        response = await make_request(
            client, 'GET', 'https://www.instagram.com/',
            headers={
                'User-Agent': headers['User-Agent'],
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Dest': 'document',
            },
            max_retries=2,
        )
        if response:
            # Extract CSRF token from cookies
            csrf_token = None
            for cookie_name, cookie_value in response.cookies.items():
                if cookie_name == 'csrftoken':
                    csrf_token = cookie_value
                    break

            if csrf_token:
                headers['X-CSRFToken'] = csrf_token
                Actor.log.info('Session initialized with CSRF token')
            else:
                Actor.log.info('Session initialized (no CSRF token found in cookies)')
        else:
            Actor.log.warning('Could not initialize session with Instagram')
    except Exception as e:
        Actor.log.warning(f'Session initialization error: {e}')

    return headers


async def get_user_id(client: httpx.AsyncClient, username: str, headers: dict) -> str | None:
    """Get user ID from username via Instagram's web API."""
    url = f'https://www.instagram.com/api/v1/users/web_profile_info/?username={username}'
    response = await make_request(client, 'GET', url, headers=headers)

    if not response or response.status_code != 200:
        Actor.log.warning(f'Failed to get user info for {username}: HTTP {response.status_code if response else "no response"}')
        # Fallback: try scraping the profile page
        return await get_user_id_from_page(client, username, headers)

    try:
        data = response.json()
        user_data = data.get('data', {}).get('user', {})
        user_id = str(user_data.get('id', ''))
        if user_id:
            return user_id
    except Exception as e:
        Actor.log.warning(f'Error parsing user info for {username}: {e}')

    return await get_user_id_from_page(client, username, headers)


async def get_user_id_from_page(client: httpx.AsyncClient, username: str, headers: dict) -> str | None:
    """Fallback: get user ID by scraping the profile page HTML."""
    page_headers = {
        'User-Agent': headers['User-Agent'],
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Dest': 'document',
    }

    response = await make_request(client, 'GET', f'https://www.instagram.com/{username}/', headers=page_headers)
    if not response or response.status_code != 200:
        return None

    text = response.text
    # Look for user ID in the page source
    patterns = [
        r'"user_id"\s*:\s*"(\d+)"',
        r'"profilePage_(\d+)"',
        r'"id"\s*:\s*"(\d+)".*?"username"\s*:\s*"' + re.escape(username) + r'"',
        r'"owner"\s*:\s*\{\s*"id"\s*:\s*"(\d+)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            Actor.log.info(f'Found user ID from page HTML for {username}: {match.group(1)}')
            return match.group(1)

    return None


async def scrape_user_reels(
    client: httpx.AsyncClient,
    user_id: str,
    username: str,
    input_url: str,
    results_limit: int,
    date_filter: datetime | None,
    skip_pinned: bool,
    include_shares: bool,
    headers: dict,
) -> list[dict]:
    """Scrape reels from a user profile using the REST clips endpoint (primary)."""
    reels = []
    max_id = None

    Actor.log.info(f'Using REST API /clips/user/ for {username}')

    while len(reels) < results_limit:
        try:
            url = f'{INSTAGRAM_API_URL}/clips/user/'
            payload = {
                'target_user_id': user_id,
                'page_size': min(12, results_limit - len(reels)),
            }
            if max_id:
                payload['max_id'] = max_id

            response = await make_request(client, 'POST', url, headers=headers, data=payload)

            if not response or response.status_code != 200:
                status = response.status_code if response else 'no response'
                Actor.log.warning(f'REST clips endpoint returned {status} for {username}, trying GraphQL fallback...')
                reels_gql = await scrape_user_reels_graphql(
                    client, user_id, username, input_url, results_limit - len(reels), date_filter, skip_pinned, include_shares, headers
                )
                reels.extend(reels_gql)
                break

            data = response.json()
            items = data.get('items', [])
            if not items:
                Actor.log.info(f'No more reels from REST API for {username}')
                break

            for item in items:
                if len(reels) >= results_limit:
                    break

                media = item.get('media', item)
                reel_data = parse_reel_data(media, input_url)

                if date_filter and reel_data.get('timestamp'):
                    reel_timestamp = datetime.fromisoformat(reel_data['timestamp'])
                    if reel_timestamp < date_filter:
                        continue

                if skip_pinned and reel_data.get('isPinned', False):
                    continue

                if not include_shares:
                    reel_data['sharesCount'] = None

                reels.append(reel_data)

            paging_info = data.get('paging_info', {})
            max_id = paging_info.get('max_id')
            has_more = paging_info.get('more_available', False)

            if not has_more or not max_id:
                break

            await asyncio.sleep(random.uniform(1.5, 3.0))

        except Exception as e:
            Actor.log.error(f'Error scraping reels for {username}: {e}')
            break

    return reels


async def scrape_user_reels_graphql(
    client: httpx.AsyncClient,
    user_id: str,
    username: str,
    input_url: str,
    results_limit: int,
    date_filter: datetime | None,
    skip_pinned: bool,
    include_shares: bool,
    headers: dict,
) -> list[dict]:
    """Fallback: scrape reels using the user media timeline GraphQL endpoint."""
    reels = []
    end_cursor = None
    has_next = True

    # Use the user media query which is more stable than the clips-specific one
    while has_next and len(reels) < results_limit:
        try:
            variables = {
                'id': user_id,
                'first': min(12, results_limit - len(reels)),
            }
            if end_cursor:
                variables['after'] = end_cursor

            params = {
                'query_hash': '69cba40317214236af40e7efa697781d',
                'variables': json.dumps(variables),
            }

            response = await make_request(
                client, 'GET', INSTAGRAM_GRAPHQL_URL,
                headers=headers, params=params,
            )

            if not response or response.status_code != 200:
                Actor.log.warning(f'GraphQL media timeline also failed for {username}')
                # Last resort: try fetching individual user page for reels
                reels_page = await scrape_user_reels_from_page(client, username, input_url, results_limit - len(reels), headers)
                reels.extend(reels_page)
                break

            data = response.json()

            # Navigate the GraphQL response
            user_data = data.get('data', {}).get('user', {})
            media_data = user_data.get('edge_owner_to_timeline_media', {})
            edges = media_data.get('edges', [])
            page_info = media_data.get('page_info', {})

            if not edges:
                Actor.log.info(f'No more media found via GraphQL for {username}')
                break

            for edge in edges:
                if len(reels) >= results_limit:
                    break

                node = edge.get('node', {})
                # Only process video/reel content
                if not node.get('is_video', False):
                    continue

                reel_data = parse_reel_data(node, input_url)

                if date_filter and reel_data.get('timestamp'):
                    reel_timestamp = datetime.fromisoformat(reel_data['timestamp'])
                    if reel_timestamp < date_filter:
                        continue

                if skip_pinned and reel_data.get('isPinned', False):
                    continue

                if not include_shares:
                    reel_data['sharesCount'] = None

                reels.append(reel_data)

            end_cursor = page_info.get('end_cursor')
            has_next = page_info.get('has_next_page', False)

            if not has_next or not end_cursor:
                break

            await asyncio.sleep(random.uniform(1.5, 3.0))

        except Exception as e:
            Actor.log.error(f'Error in GraphQL reels scraping for {username}: {e}')
            break

    return reels


async def scrape_user_reels_from_page(
    client: httpx.AsyncClient,
    username: str,
    input_url: str,
    results_limit: int,
    headers: dict,
) -> list[dict]:
    """Last resort: extract reel shortcodes from the profile page and fetch individually."""
    reels = []
    page_headers = {
        'User-Agent': headers['User-Agent'],
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Dest': 'document',
    }

    # Fetch reels tab page
    response = await make_request(client, 'GET', f'https://www.instagram.com/{username}/reels/', headers=page_headers)
    if not response or response.status_code != 200:
        Actor.log.warning(f'Could not fetch reels page for {username}')
        return reels

    text = response.text

    # Extract shortcodes from the page
    shortcodes = re.findall(r'"shortcode"\s*:\s*"([A-Za-z0-9_-]+)"', text)
    # Deduplicate while preserving order
    seen = set()
    unique_shortcodes = []
    for sc in shortcodes:
        if sc not in seen:
            seen.add(sc)
            unique_shortcodes.append(sc)

    Actor.log.info(f'Found {len(unique_shortcodes)} shortcodes from page HTML for {username}')

    for shortcode in unique_shortcodes[:results_limit]:
        reel = await scrape_single_reel(client, shortcode, input_url, True, headers)
        if reel:
            reels.append(reel)
            Actor.log.info(f'Fetched reel {shortcode} from page fallback')
        await asyncio.sleep(random.uniform(1.0, 2.0))

    return reels


async def scrape_single_reel(
    client: httpx.AsyncClient,
    shortcode: str,
    input_url: str,
    include_shares: bool,
    headers: dict,
) -> dict | None:
    """Scrape a single reel by its shortcode."""
    # Try the media info endpoint
    url = f'{INSTAGRAM_API_URL}/media/{shortcode}/info/'
    response = await make_request(client, 'GET', url, headers=headers)

    if response and response.status_code == 200:
        try:
            data = response.json()
            items = data.get('items', [])
            if items:
                reel_data = parse_reel_data(items[0], input_url)
                if not include_shares:
                    reel_data['sharesCount'] = None
                return reel_data
        except Exception:
            pass

    # Fallback: GraphQL query
    variables = json.dumps({
        'shortcode': shortcode,
        'child_comment_count': 10,
        'fetch_comment_count': 10,
        'parent_comment_count': 10,
        'has_threaded_comments': True,
    })
    params = {
        'query_hash': '9f8827793ef34641b2fb195d4d41151c',
        'variables': variables,
    }
    response = await make_request(client, 'GET', INSTAGRAM_GRAPHQL_URL, headers=headers, params=params)

    if response and response.status_code == 200:
        try:
            data = response.json()
            media = data.get('data', {}).get('shortcode_media', {})
            if media:
                reel_data = parse_reel_data(media, input_url)
                if not include_shares:
                    reel_data['sharesCount'] = None
                return reel_data
        except Exception:
            pass

    Actor.log.warning(f'Could not fetch reel {shortcode}')
    return None


async def download_video(client: httpx.AsyncClient, video_url: str, shortcode: str, username: str) -> str | None:
    """Download a video and store it in the key-value store."""
    if not video_url:
        return None

    try:
        response = await client.get(
            video_url,
            headers={'User-Agent': random.choice(USER_AGENTS)},
            follow_redirects=True,
            timeout=60.0,
        )
        if response.status_code != 200:
            Actor.log.warning(f'Failed to download video for {shortcode}: HTTP {response.status_code}')
            return None

        key = f'{shortcode}_Video_by_{username}'
        content_type = response.headers.get('content-type', 'video/mp4')
        await Actor.set_value(key, response.content, content_type=content_type)

        store_info = await Actor.open_key_value_store()
        store_id = store_info._id if hasattr(store_info, '_id') else 'default'
        return f'https://api.apify.com/v2/key-value-stores/{store_id}/records/{key}'

    except Exception as e:
        Actor.log.warning(f'Error downloading video for {shortcode}: {e}')
        return None


async def main() -> None:
    """Main entry point for the Clonify Scraper actor."""
    async with Actor:
        actor_input = await Actor.get_input() or {}

        usernames = actor_input.get('username', [])
        results_limit = actor_input.get('resultsLimit', 10)
        only_posts_newer_than = actor_input.get('onlyPostsNewerThan')
        skip_pinned = actor_input.get('skipPinnedPosts', False)
        include_shares = actor_input.get('includeSharesCount', False)
        include_transcript = actor_input.get('includeTranscript', False)
        include_downloaded_video = actor_input.get('includeDownloadedVideo', False)

        if not usernames:
            await Actor.fail(status_message='No usernames or URLs provided. Please add at least one Instagram username, profile URL, or reel URL.')
            return

        date_filter = parse_date_filter(only_posts_newer_than)

        # Set up proxy
        proxy_url = await get_proxy_url()
        if proxy_url:
            Actor.log.info('Using Apify proxy for requests')
        else:
            Actor.log.warning('No proxy available. Requests may be rate-limited by Instagram.')

        Actor.log.info(f'Starting scrape for {len(usernames)} input(s), limit={results_limit}')

        client = await create_client(proxy_url)
        try:
            # Initialize session (get cookies/CSRF)
            headers = await initialize_session(client)

            total_reels = 0

            for raw_input in usernames:
                parsed = parse_input_item(raw_input)
                Actor.log.info(f'Processing: {parsed["type"]} = {parsed["value"]} (from: {raw_input})')

                if parsed['type'] == 'reel_url':
                    reel = await scrape_single_reel(
                        client, parsed['value'], raw_input, include_shares, headers
                    )
                    if reel:
                        if include_downloaded_video and reel.get('videoUrl'):
                            downloaded_url = await download_video(
                                client, reel['videoUrl'], reel.get('shortCode', ''), reel.get('ownerUsername', '')
                            )
                            reel['downloadedVideo'] = downloaded_url
                        else:
                            reel['downloadedVideo'] = None

                        if not include_transcript:
                            reel['transcript'] = None

                        await Actor.push_data(reel)
                        total_reels += 1
                        Actor.log.info(f'Scraped reel: {parsed["value"]}')

                else:
                    if parsed['type'] == 'username':
                        user_id = await get_user_id(client, parsed['value'], headers)
                        if not user_id:
                            Actor.log.warning(f'Could not resolve username: {parsed["value"]}')
                            continue
                        username = parsed['value']
                    else:
                        user_id = parsed['value']
                        username = parsed['value']

                    Actor.log.info(f'Scraping reels for user {username} (ID: {user_id})')

                    reels = await scrape_user_reels(
                        client, user_id, username, raw_input,
                        results_limit, date_filter, skip_pinned, include_shares, headers
                    )

                    for reel in reels:
                        if include_downloaded_video and reel.get('videoUrl'):
                            downloaded_url = await download_video(
                                client, reel['videoUrl'], reel.get('shortCode', ''), reel.get('ownerUsername', '')
                            )
                            reel['downloadedVideo'] = downloaded_url
                        else:
                            reel['downloadedVideo'] = None

                        if not include_transcript:
                            reel['transcript'] = None

                        await Actor.push_data(reel)
                        total_reels += 1

                    Actor.log.info(f'Scraped {len(reels)} reels for {username}')

                await asyncio.sleep(random.uniform(1, 2))

            Actor.log.info(f'Done! Total reels scraped: {total_reels}')

        finally:
            await client.aclose()
