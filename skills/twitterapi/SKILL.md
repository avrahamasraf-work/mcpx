---
name: twitterapi
description: Search X (Twitter) users, tweets, replies, and full threads in read-only mode via TwitterAPI.io with cursor pagination.
server: twitterapi
---
# TwitterAPI (`twitterapi`)

Use this skill for read-only X (Twitter) lookups powered by TwitterAPI.io.

## Tools & Parameters

- `search_users(query, cursor="")` — search accounts by keyword, name, or handle.
- `get_user(username)` — fetch a single profile (`@` prefix optional).
- `get_user_tweets(username="", user_id="", include_replies=False, cursor="")` — newest tweets from a user (up to 20 per page). Provide `user_id` when already known (takes precedence over `username`).
- `search_tweets(query, query_type="Latest", cursor="")` — advanced search (max `query` length 512 chars; `query_type` is `"Latest"` or `"Top"`). Useful operators: `from:username`, `OR`, `-filter:replies`, `since_time:<unix_sec>`, `until_time:<unix_sec>`, `since_id:<tweet_id>`.
- `get_tweet_replies(tweet_id, sort_by="Relevance", cursor="")` — read replies to a tweet (`sort_by` is `"Relevance"`, `"Latest"`, or `"Likes"`). Accepts either a numeric tweet ID or a full `x.com` / `twitter.com` status URL.
- `get_tweet_thread(tweet_id, cursor="")` — fetch full parent/reply thread context for a numeric tweet ID or status URL.

## Pagination Pattern

Every list tool returns:
- `count`: number of items in the current page
- `has_next_page`: boolean indicating more pages exist
- `next_cursor`: pass back as `cursor` on the next call while `has_next_page` is `true`
