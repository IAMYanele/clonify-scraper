"""Clonify Scraper - Instagram Reel Scraper Actor.

Scrapes Instagram reels data from public profiles and reel URLs.
"""

from __future__ import annotations

import re
import json
import asyncio
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import httpx
from apify import Actor


INSTAGRAM_GRAPHQL_URL = 'https://www.instagram.com/graphql/query/'
INSTAGRAM_API_URL = 'https://www.instagram.com/api/v1'

REELS_QUERY_HASH = 'b02aae7ae512e5b138c7e0e76c111950'

COMMON_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': '*/*',
    'Accept-Language': 'en-US,en;q=0.9',
    'X-IG-App-ID': '936619743392459',
    'X-Requested-With': 'XMLHttpRequest',
    'Sec-Fetch-Site': 'same-origin',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Dest': 'empty',
    'Referer': 'https://www.instagram.com/',
}


def parse_input_item(item: str) -> dict:
    """Parse a single input item into a type and value.

    Returns dict with 'type' ('username', 'user_id', 'reel_url') and 'value'.
    """
    item = item.strip()

    # Direct reel URL: /reel/, /reels/, /p/ patterns
    reel_patterns = [
        r'instagram\.com/reel/([A-Za-z0-9_-]+)',
        r'instagram\.com/reels/([A-Za-z0-9_-]+)',
        r'instagram\.com/p/([A-Za-z0-9_-]+)',
    ]
    for pattern in reel_patterns:
        match = re.search(pattern, item)
        if match:
            return {'type': 'reel_url', 'value': match.group(1)}

    # Profile URL
    profile_match = re.search(r'instagram\.com/([A-Za-z0-9_.]+)/?', item)
    if profile_match:
        username = profile_match.group(1)
        if username not in ('p', 'reel', 'reels', 'explore', 'accounts', 'stories'):
            return {'type': 'username', 'value': username}

    # Pure numeric = user ID
    if item.isdigit():
        return {'type': 'user_id', 'value': item}

    # Otherwise treat as username
    return {'type': 'username', 'value': item.lstrip('@')}


def parse_date_filter(date_str: str | None) -> datetime | None:
    """Parse the onlyPostsNewerThan input into a datetime object."""
    if not date_str:
        return None

    # Relative date: "3 days", "2 weeks", etc.
    relative_match = re.match(r'^(\d+)\s*(minute|hour|day|week|month|year)s?$', date_str)
    if relative_match:
        amount = int(relative_match.group(1))
        unit = relative_match.group(2)
        now = datetime.now(timezone.utc)
        if unit == 'minute':
            return now - timedelta(minutes=amount)
        elif unit == 'hour':
            return now - timedelta(hours=amount)
        elif unit == 'day':
            return now - timedelta(days=amount)
        elif unit == 'week':
            return now - timedelta(weeks=amount)
        elif unit == 'month':
            return now - timedelta(days=amount * 30)
        elif unit == 'year':
            return now - timedelta(days=amount * 365)

    # Absolute date: YYYY-MM-DD or ISO format
    for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M', '%Y-%m-%d'):
        try:
            dt = datetime.strptime(date_str, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def extract_hashtags(caption: str) -> list[str]:
    """Extract hashtags from caption text."""
    if not caption:
        return []
    return re.findall(r'#(\w+)', caption)


def extract_mentions(caption: str) -> list[str]:
    """Extract @mentions from caption text."""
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

    # Handle edge_media_to_caption format (GraphQL)
    if not caption_text:
        edges = (media.get('edge_media_to_caption', {}) or {}).get('edges', [])
        if edges:
            caption_text = edges[0].get('node', {}).get('text', '')

    owner = media.get('owner', {}) or {}
    user = media.get('user', {}) or {}

    # Get counts - handle both API formats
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
    view_count = (
        media.get('view_count')
        or media.get('video_view_count')
        or media.get('play_count')
        or 0
    )

    # Timestamp
    taken_at = media.get('taken_at') or media.get('taken_at_timestamp')
    timestamp = None
    if taken_at:
        try:
            timestamp = datetime.fromtimestamp(int(taken_at), tz=timezone.utc).isoformat()
        except (ValueError, TypeError, OSError):
            timestamp = None

    # Images
    images = []
    image_versions = media.get('image_versions2', {})
    if image_versions:
        candidates = image_versions.get('candidates', [])
        for candidate in candidates[:2]:
            url = candidate.get('url', '')
            if url:
                images.append(url)
    # GraphQL format
    if not images:
        display_url = media.get('display_url')
        if display_url:
            images.append(display_url)
        thumbnail = media.get('thumbnail_src')
        if thumbnail:
            images.append(thumbnail)

    # Video URL
    video_url = media.get('video_url', '') or ''
    video_versions = media.get('video_versions', [])
    if video_versions and not video_url:
        video_url = video_versions[0].get('url', '')

    # Duration
    video_duration = media.get('video_duration') or media.get('video_duration_in_ms')
    if video_duration and isinstance(video_duration, (int, float)) and video_duration > 1000:
        video_duration = video_duration / 1000  # Convert ms to seconds

    # Short code
    shortcode = media.get('code') or media.get('shortcode', '')

    # Dimensions
    dimensions = media.get('dimensions', {}) or {}
    original_height = media.get('original_height') or dimensions.get('height')
    original_width = media.get('original_width') or dimensions.get('width')

    # Latest comments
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

    # Music info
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

    # Tagged users
    tagged_users = []
    usertags = media.get('usertags', {}) or {}
    tag_list = usertags.get('in', []) or []
    for tag in tag_list:
        tag_user = tag.get('user', {}) or {}
        tagged_users.append(tag_user.get('username', ''))
    tagged_users = [u for u in tagged_users if u]

    # Product type
    product_type = media.get('product_type', media.get('media_type', ''))
    if product_type == 2:
        product_type = 'clips'

    owner_username = owner.get('username', '') or user.get('username', '')
    owner_full_name = owner.get('full_name', '') or user.get('full_name', '')
    owner_id = str(owner.get('pk', '') or owner.get('id', '') or user.get('pk', '') or user.get('pk_id', '') or '')

    result = {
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

    return result


async def get_user_id(client: httpx.AsyncClient, username: str) -> str | None:
    """Get user ID from username via Instagram's web API."""
    try:
        url = f'https://www.instagram.com/api/v1/users/web_profile_info/?username={username}'
        response = await client.get(url, headers=COMMON_HEADERS)
        if response.status_code != 200:
            Actor.log.warning(f'Failed to get user info for {username}: HTTP {response.status_code}')
            return None

        data = response.json()
        user_data = data.get('data', {}).get('user', {})
        return str(user_data.get('id', ''))
    except Exception as e:
        Actor.log.warning(f'Error getting user ID for {username}: {e}')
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
) -> list[dict]:
    """Scrape reels from a user profile."""
    reels = []
    end_cursor = None
    has_next = True

    while has_next and len(reels) < results_limit:
        try:
            variables = {
                'data': {
                    'include_feed_video': True,
                    'page_size': min(12, results_limit - len(reels)),
                    'target_user_id': user_id,
                },
            }
            if end_cursor:
                variables['data']['max_id'] = end_cursor

            params = {
                'doc_id': '8545021342264585',
                'variables': json.dumps(variables),
            }

            response = await client.get(
                INSTAGRAM_GRAPHQL_URL,
                params=params,
                headers=COMMON_HEADERS,
            )

            if response.status_code != 200:
                Actor.log.warning(f'Failed to fetch reels for {username}: HTTP {response.status_code}')
                # Try alternate endpoint
                reels_alt = await scrape_user_reels_alt(
                    client, user_id, username, input_url, results_limit, date_filter, skip_pinned
                )
                reels.extend(reels_alt)
                break

            data = response.json()

            # Navigate response structure
            xdt_data = data.get('data', {}).get('xdt_api__v1__clips__user__connection_v2', {})
            edges = xdt_data.get('edges', [])
            page_info = xdt_data.get('page_info', {})

            if not edges:
                Actor.log.info(f'No more reels found for {username}')
                break

            for edge in edges:
                if len(reels) >= results_limit:
                    break

                node = edge.get('node', {})
                media = node.get('media', node)

                reel_data = parse_reel_data(media, input_url)

                # Apply date filter
                if date_filter and reel_data.get('timestamp'):
                    reel_timestamp = datetime.fromisoformat(reel_data['timestamp'])
                    if reel_timestamp < date_filter:
                        continue

                # Skip pinned if requested
                if skip_pinned and reel_data.get('isPinned', False):
                    continue

                if not include_shares:
                    reel_data['sharesCount'] = None

                reels.append(reel_data)

            end_cursor = page_info.get('end_cursor')
            has_next = page_info.get('has_next_page', False)

            if not has_next or not end_cursor:
                break

            # Brief delay between pagination requests
            await asyncio.sleep(1)

        except Exception as e:
            Actor.log.error(f'Error scraping reels for {username}: {e}')
            break

    return reels


async def scrape_user_reels_alt(
    client: httpx.AsyncClient,
    user_id: str,
    username: str,
    input_url: str,
    results_limit: int,
    date_filter: datetime | None,
    skip_pinned: bool,
) -> list[dict]:
    """Alternate method to scrape reels using the clips/user endpoint."""
    reels = []
    max_id = None

    while len(reels) < results_limit:
        try:
            url = f'{INSTAGRAM_API_URL}/clips/user/'
            payload = {
                'target_user_id': user_id,
                'page_size': min(12, results_limit - len(reels)),
            }
            if max_id:
                payload['max_id'] = max_id

            response = await client.post(url, data=payload, headers=COMMON_HEADERS)

            if response.status_code != 200:
                Actor.log.warning(f'Alt endpoint failed for {username}: HTTP {response.status_code}')
                break

            data = response.json()
            items = data.get('items', [])
            if not items:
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

                reels.append(reel_data)

            paging_info = data.get('paging_info', {})
            max_id = paging_info.get('max_id')
            has_more = paging_info.get('more_available', False)

            if not has_more or not max_id:
                break

            await asyncio.sleep(1)

        except Exception as e:
            Actor.log.error(f'Error in alt reels scraping for {username}: {e}')
            break

    return reels


async def scrape_single_reel(
    client: httpx.AsyncClient,
    shortcode: str,
    input_url: str,
    include_shares: bool,
) -> dict | None:
    """Scrape a single reel by its shortcode."""
    try:
        # Try the media info endpoint first
        url = f'{INSTAGRAM_API_URL}/media/{shortcode}/info/'
        response = await client.get(url, headers=COMMON_HEADERS)

        if response.status_code == 200:
            data = response.json()
            items = data.get('items', [])
            if items:
                reel_data = parse_reel_data(items[0], input_url)
                if not include_shares:
                    reel_data['sharesCount'] = None
                return reel_data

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
        response = await client.get(INSTAGRAM_GRAPHQL_URL, params=params, headers=COMMON_HEADERS)

        if response.status_code == 200:
            data = response.json()
            media = data.get('data', {}).get('shortcode_media', {})
            if media:
                reel_data = parse_reel_data(media, input_url)
                if not include_shares:
                    reel_data['sharesCount'] = None
                return reel_data

        Actor.log.warning(f'Could not fetch reel {shortcode}: HTTP {response.status_code}')
        return None

    except Exception as e:
        Actor.log.error(f'Error scraping reel {shortcode}: {e}')
        return None


async def download_video(client: httpx.AsyncClient, video_url: str, shortcode: str, username: str) -> str | None:
    """Download a video and store it in the key-value store."""
    if not video_url:
        return None

    try:
        response = await client.get(video_url, headers={'User-Agent': COMMON_HEADERS['User-Agent']}, follow_redirects=True)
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
            Actor.log.error('No usernames or URLs provided in input.')
            await Actor.fail(status_message='No usernames or URLs provided. Please add at least one Instagram username, profile URL, or reel URL.')
            return

        date_filter = parse_date_filter(only_posts_newer_than)

        Actor.log.info(f'Starting scrape for {len(usernames)} input(s), limit={results_limit}')

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=5),
        ) as client:
            total_reels = 0

            for raw_input in usernames:
                parsed = parse_input_item(raw_input)
                Actor.log.info(f'Processing: {parsed["type"]} = {parsed["value"]} (from: {raw_input})')

                if parsed['type'] == 'reel_url':
                    # Scrape single reel
                    reel = await scrape_single_reel(
                        client, parsed['value'], raw_input, include_shares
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
                    # Resolve username to user ID if needed
                    if parsed['type'] == 'username':
                        user_id = await get_user_id(client, parsed['value'])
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
                        results_limit, date_filter, skip_pinned, include_shares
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

                # Brief delay between different inputs
                await asyncio.sleep(0.5)

        Actor.log.info(f'Done! Total reels scraped: {total_reels}')
