"""
FastAPI admin approval API, deployed to Lambda behind API Gateway via
Mangum. Thin routing layer only -- every endpoint here just validates the
request shape and calls into service.py, which holds the actual logic and
is what's unit tested (see tests/test_admin_api_service.py and its header
comment for why: fastapi/pydantic weren't installable in this sandbox, so
this file's routes are untested/unverified this session -- same "logic
verified, deployment isn't" status as the other functions, just with the
line drawn one layer further out here since even the framework glue
couldn't be exercised. Review this file itself with a bit more scrutiny
before deploying than you would code that was actually run.

Implements the workflow the architecture doc decided on: list/inspect
pending review_queue rows, approve (applies the proposed value) or reject
(discards it, keeps the current value) them, and a small products listing/
publish-toggle surface for managing the `published` flag the consumer site
and BowlerDepot sync will read.
"""
from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from mangum import Mangum
from pydantic import BaseModel

import service

app = FastAPI(title="Bowling Ball Scraper Admin API")


def get_caller(request: Request) -> dict:
    """FastAPI dependency exposing WHO is calling this API (task #465-473,
    Al: "a more sophisticated admin spa... has users"). Mangum stores the
    original Lambda event at `request.scope["aws.event"]`; the actual
    identity-extraction logic lives in service.resolve_caller_from_event
    (unit-tested there -- this function itself can't be, since fastapi/
    Request aren't exercisable in this sandbox, see this file's own header
    comment) so this stays a thin one-line wrapper, same "app.py routes,
    service.py decides" split as every other endpoint here.

    Used below to let resolved_by default to the authenticated caller
    instead of always requiring a client-supplied value -- see
    ApproveRequest/RejectRequest's own updated docstrings. NOT yet used to
    hard-gate any route on caller["role"] -- see resolve_caller_from_event's
    own docstring for why that's deliberately still future work, not part
    of this initial wiring."""
    event = request.scope.get("aws.event", {})
    return service.resolve_caller_from_event(event)


class ApproveRequest(BaseModel):
    # Optional as of task #468 -- when omitted, the route falls back to
    # the authenticated caller's own identity (via get_caller() above)
    # rather than requiring every client to know/supply it. Still
    # accepted explicitly for backward compatibility with existing
    # scripts/admin-site/index.html calls that already send it, and for
    # any case where a caller wants to attribute an action to someone
    # other than themselves (e.g. reassigning credit).
    resolved_by: Optional[str] = None


class RejectRequest(BaseModel):
    resolved_by: Optional[str] = None
    reason: Optional[str] = None


class PublishRequest(BaseModel):
    published: bool


class ImageUpdateRequest(BaseModel):
    # Both optional/independent -- a caller sets whichever it's actually
    # changing (see service.update_product_image's docstring). Pydantic's
    # default None for an unset Optional field is what lets service.py
    # distinguish "not provided" from "explicitly set to False".
    is_visible: Optional[bool] = None
    is_thumbnail: Optional[bool] = None


class ImageReorderRequest(BaseModel):
    image_ids: list[str]


class CategoryCreateRequest(BaseModel):
    name: str
    slug: Optional[str] = None  # defaults to slugified name, see service.create_category
    description: Optional[str] = None
    parent_id: Optional[str] = None  # null = top-level category
    product_type: Optional[str] = None


class CategoryUpdateRequest(BaseModel):
    # Partial update. parent_id is the one field where an explicit null
    # means something ("move to top level"), so the route checks
    # model_fields_set to tell "sent null" apart from "not sent" -- see
    # service.update_category's _UNSET sentinel.
    name: Optional[str] = None
    slug: Optional[str] = None
    description: Optional[str] = None
    product_type: Optional[str] = None
    parent_id: Optional[str] = None


class CategoryReorderRequest(BaseModel):
    parent_id: Optional[str] = None  # which sibling group; null = top level
    ordered_ids: list[str]


class LearnVideoCreateRequest(BaseModel):
    url: str  # any YouTube link or bare id, see service.parse_youtube_video_id
    category_id: str


class LearnVideoUpdateRequest(BaseModel):
    category_id: Optional[str] = None


class ArticleSignageUpdateRequest(BaseModel):
    # Migration 045 (runbook 6cn): any subset.
    selected_still_key: Optional[str] = None
    tagline: Optional[str] = None
    approved: Optional[bool] = None


class ArticleSignageGenerateRequest(BaseModel):
    # Runbook 6co: which image the stills are outpainted from.
    source: str = "action_shot"  # action_shot | product_shot | new


class ArticleSocialPostsUpdateRequest(BaseModel):
    # Migration 042: facebook, instagram, x, tiktok_hook, tiktok_caption.
    social_posts: dict


class LearnVideoGenerateArticleRequest(BaseModel):
    # Same modes as the product article routes: "both" (text + images),
    # "text", "images", "action_shot", "product_shot".
    mode: str = "both"


class LearnVideoManualTranscriptRequest(BaseModel):
    # Text copied from YouTube's "Show transcript" panel -- timestamps are
    # stripped server-side, see service.normalize_pasted_transcript.
    transcript: str


class PlotterPositionRequest(BaseModel):
    # oil_rating/motion_rating both required, not independently-optional
    # like ImageUpdateRequest's fields -- see service.set_plotter_
    # position's docstring for why a plotter position is meaningless with
    # only one axis set. source defaults to 'manual' -- an admin correcting
    # an estimate via the admin site never has to think about this field;
    # scripts/backfill_plotter_chart_positions.py is the one caller that
    # passes 'chart' explicitly (see migration 012's header comment for
    # the three source values and what each means).
    # Tenths allowed since migration 043 (numeric(3,1); Postgres rounds
    # anything finer) -- a manual correction can be as precise as v3's.
    oil_rating: float
    motion_rating: float
    source: Literal["chart", "estimated", "manual"] = "manual"


class ReassignRequest(BaseModel):
    product_id: str
    # Optional: stamped on the ORIGIN row's rejected tombstone only (see
    # service.reassign_video_candidate's docstring), not on the target --
    # same "who did this" audit field approve/reject use elsewhere.
    resolved_by: Optional[str] = None


class ArticleBigcommerceSyncRequest(BaseModel):
    # 028_product_articles_bigcommerce_sync.sql -- same single-field
    # boolean-toggle shape as PublishRequest above, not ApproveRequest/
    # RejectRequest's review-workflow shape (no resolved_by: this isn't a
    # review resolution, see service.set_article_bigcommerce_sync's own
    # docstring for why).
    sync_to_bigcommerce: bool


class SelectImageCandidateRequest(BaseModel):
    # Optional, same as ReassignRequest.resolved_by above -- see
    # service.select_article_image_candidate's own docstring for why it's
    # accepted but not currently persisted anywhere. Picking a candidate
    # is a lightweight action (like reordering product images), not a
    # review/approve workflow, so there's no required body at all.
    resolved_by: Optional[str] = None


class PriceSiteCreateRequest(BaseModel):
    name: str
    # Site-SEARCH config -- what price_checker's discovery job uses to
    # find candidate product URLs on this site (see
    # service.create_price_site's docstring). {query} in
    # search_url_template gets url-encoded and substituted by
    # price_checker.search_site_for_product. Optional now (016_price_
    # tracking_bigcommerce.sql) -- REQUIRED for fetch_method='scrape'
    # (the default) but not for 'api', enforced by the DB's own
    # price_sites_fetch_method_fields_check, not re-validated here.
    search_url_template: Optional[str] = None
    result_link_selector: Optional[str] = None
    # Price-PAGE config -- what checking uses once a candidate is approved.
    default_css_selector: Optional[str] = None
    notes: Optional[str] = None
    # 'scrape' (the original generic search+selector design) or 'api'
    # (currently only 'bigcommerce', BowlerDepot) -- see
    # service.create_price_site's docstring.
    fetch_method: str = "scrape"
    api_provider: Optional[str] = None
    base_url: Optional[str] = None


class PriceSiteUpdateRequest(BaseModel):
    # All optional/independent, same convention as ImageUpdateRequest --
    # a caller sets whichever field it's actually changing (see
    # service.update_price_site's docstring).
    name: Optional[str] = None
    search_url_template: Optional[str] = None
    result_link_selector: Optional[str] = None
    default_css_selector: Optional[str] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None
    fetch_method: Optional[str] = None
    api_provider: Optional[str] = None
    base_url: Optional[str] = None


class BlockedChannelCreateRequest(BaseModel):
    # Matched case-insensitively against product_videos.channel_title by
    # bowlerdepot_video_sync's list_videos_needing_sync -- see
    # 021_blocked_video_channels.sql's header comment for why display
    # name (not a stable channel_id) is what's captured/matched.
    channel_title: str
    note: Optional[str] = None


class ManualSeedUrlCreateRequest(BaseModel):
    # See 027_manual_seed_urls.sql's header comment for the real Storm
    # Equinox orphan-page incident this exists for. brand_id, not a
    # platform/brand name string, same "let the caller already know the
    # real UUID" convention every other brand_id-keyed create endpoint in
    # this file uses (e.g. ProductPriceSourceCreateRequest's price_site_id).
    brand_id: str
    url: str
    note: Optional[str] = None


class ProductPriceSourceCreateRequest(BaseModel):
    # Manual-override path only -- see service.create_product_price_source's
    # docstring. The normal way a product_price_sources row comes into
    # being is price_checker's discovery job finding it automatically;
    # this endpoint is for when that search missed or found the wrong URL.
    price_site_id: str
    product_url: str
    # None = use the site's own default_css_selector (see
    # service.create_product_price_source's docstring) -- only set this
    # when this one product's page needs a different selector.
    css_selector: Optional[str] = None
    resolved_by: Optional[str] = None
    # Only meaningful for a manual override against an 'api'-fetch_method
    # site (016_price_tracking_bigcommerce.sql) -- e.g. an admin manually
    # attaching a BowlerDepot product id discovery missed.
    external_product_id: Optional[str] = None


class ProductPriceSourceUpdateRequest(BaseModel):
    product_url: Optional[str] = None
    css_selector: Optional[str] = None
    is_active: Optional[bool] = None


class TranscriptSubmitRequest(BaseModel):
    # transcript defaults to "" (not required) so the same endpoint also
    # accepts an honest "checked, no captions available" result from the
    # home fetcher, not just successful transcripts -- see
    # service.submit_video_transcript's docstring.
    transcript: str = ""
    transcript_note: Optional[str] = None


class TranscriptFetcherHeartbeatRequest(BaseModel):
    # Mirrors the exact summary dict scripts/home_transcript_fetcher.py's
    # run() already builds and logs locally on the Pi (`{"total": ...,
    # "got_transcript": ..., "no_captions": ..., "errors": ...}`) plus
    # fetcher_name identifying which of the two Pi scripts sent it -- see
    # service.record_transcript_fetcher_run's docstring.
    fetcher_name: str
    total: int
    got_transcript: int
    no_captions: int
    errors: int


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/admin/dashboard")
def get_dashboard():
    # Backs the new Dashboard tab -- Al: "can we create an admin
    # dashboard with some KPIs and top 10 lists... we have chart.js
    # included now so we should be able to create some interesting
    # visuals." No query params: one full-catalog snapshot per load,
    # same "short, unpaginated, computed fresh every call" shape as
    # /brands -- see service.get_dashboard_summary's own docstring for
    # why this is one endpoint (four queries) rather than four separate
    # ones.
    conn = service.get_db_connection()
    try:
        return service.get_dashboard_summary(conn)
    finally:
        conn.close()


@app.get("/admin/catalog-daily-movement-history")
def get_catalog_daily_movement_history():
    # Backs the Dashboard tab's "Total Catalog Avg Daily Movement over
    # time" chart -- Al: "can we add some data over time charts to the
    # dashboard, maybe total catalog adu over time similar to what we
    # have per product 7d, 30d, 90d, 1y and all picker" (that quote
    # predates the 2026-09-06 ADU->Daily Movement rename; same metric).
    # Full history, no query params -- same "fetch once, filter
    # client-side per range button" shape as /products/{id}/sku-stock-
    # history (see service.get_catalog_daily_movement_history's own
    # docstring for the full definition and how it differs from the
    # Dashboard's own total_catalog_daily_movement KPI).
    conn = service.get_db_connection()
    try:
        return {"items": service.get_catalog_daily_movement_history(conn)}
    finally:
        conn.close()


@app.get("/admin/dashboard/days-of-supply")
def get_dashboard_days_of_supply(
    weight_lbs: Optional[str] = Query(None, description="Comma-separated weights in lbs to filter to, e.g. '15,14' -- omit for every weight"),
):
    # Backs the Dashboard's "Top 10 Days of Supply" weight-toggle filter --
    # Al: "can we put a filter so we can toggle the different weights so
    # that we can see 15 only or 15 and 14 etc." Split out from GET
    # /admin/dashboard (see service.get_top_days_of_supply's own docstring
    # for why) so toggling a weight checkbox only re-runs this one query,
    # not the other six the main Dashboard payload carries. Comma-
    # separated string -> List[int], same parsing convention public_api's
    # GET /products/plotter uses for its own `ids` param.
    conn = service.get_db_connection()
    try:
        weights = [int(w.strip()) for w in weight_lbs.split(",") if w.strip()] if weight_lbs else None
        return {
            "items": service.get_top_days_of_supply(conn, weight_lbs=weights),
            "available_weights": service.list_sku_weights(conn),
        }
    finally:
        conn.close()


@app.get("/review-queue")
def get_review_queue(
    status: str = Query("pending"),
    product_id: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    conn = service.get_db_connection()
    try:
        items = service.list_review_queue(conn, status=status, product_id=product_id, limit=limit, offset=offset)
        pending_count = service.get_pending_review_count(conn) if status == "pending" else None
        return {"items": items, "pending_count": pending_count}
    finally:
        conn.close()


@app.get("/review-queue/{review_id}")
def get_review_item(review_id: str):
    conn = service.get_db_connection()
    try:
        item = service.get_review_item(conn, review_id)
        if item is None:
            raise HTTPException(status_code=404, detail="review_queue item not found")
        return item
    finally:
        conn.close()


@app.post("/review-queue/{review_id}/approve")
def approve_review_item(review_id: str, body: ApproveRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.approve_review_item(conn, review_id, body.resolved_by or caller["resolved_by"])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        # Covers both "already resolved" and "unrecognized field_name" --
        # the row is left as-is in the DB either way (see
        # service.approve_review_item / build_update_plan), this just
        # reports why it couldn't be applied.
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/review-queue/{review_id}/reject")
def reject_review_item(review_id: str, body: RejectRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.reject_review_item(conn, review_id, body.resolved_by or caller["resolved_by"], body.reason)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.get("/brands")
def get_brands():
    # Backs the Products (and Cores) tab's brand filter dropdown -- see
    # service.list_brands' docstring. No query params: this is a short,
    # unpaginated lookup list, not a searchable/filterable collection.
    conn = service.get_db_connection()
    try:
        return {"items": service.list_brands(conn)}
    finally:
        conn.close()


@app.get("/products")
def get_products(
    published: Optional[bool] = Query(None),
    brand_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    needs_video_summary_refresh: Optional[bool] = Query(None),
    has_approved_video_summaries: Optional[bool] = Query(None),
    missing_core: Optional[bool] = Query(None),
    missing_coverstock: Optional[bool] = Query(None),
    missing_skus: Optional[bool] = Query(None),
    html_fallback_skus: Optional[bool] = Query(None),
    missing_video_candidates: Optional[bool] = Query(None),
    off_brand_site: Optional[bool] = Query(None, description="Current balls whose brand-site page discovery hasn't seen for 14+ days (runbook 6fd)"),
    source_platform: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    sort: Optional[str] = Query(None, description="'popularity', 'total_daily_movement', 'demand_score', 'newest', 'oldest', 'name_asc', or 'name_desc' (see service.list_products'/_SORT_ORDER_BY's docstring); omitted/anything else keeps the default recently-updated order"),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    conn = service.get_db_connection()
    try:
        items = service.list_products(
            conn, published=published, brand_id=brand_id, search=search,
            needs_video_summary_refresh=needs_video_summary_refresh,
            has_approved_video_summaries=has_approved_video_summaries,
            missing_core=missing_core, missing_coverstock=missing_coverstock,
            missing_skus=missing_skus, html_fallback_skus=html_fallback_skus,
            missing_video_candidates=missing_video_candidates, off_brand_site=off_brand_site,
            source_platform=source_platform, status=status, sort=sort,
            limit=limit, offset=offset,
        )
        # total added alongside the oldest/newest sort fix -- Al: "it
        # doesn't have number of pages and first and last buttons." A
        # second query (see count_products' own docstring for why not a
        # window function folded into the query above), same filters,
        # no sort/limit/offset. admin-spa's Pagination.tsx uses this to
        # show a real page count and jump to first/last; every other
        # existing caller of this endpoint (the rescrape/backfill
        # scripts, BatchJobsPage's whole-catalog paging loop) already
        # only reads `items` and ignores unrecognized response keys, so
        # this is a purely additive response-shape change.
        total = service.count_products(
            conn, published=published, brand_id=brand_id, search=search,
            needs_video_summary_refresh=needs_video_summary_refresh,
            has_approved_video_summaries=has_approved_video_summaries,
            missing_core=missing_core, missing_coverstock=missing_coverstock,
            missing_skus=missing_skus, html_fallback_skus=html_fallback_skus,
            missing_video_candidates=missing_video_candidates, off_brand_site=off_brand_site,
            source_platform=source_platform, status=status,
        )
        return {"items": items, "total": total}
    finally:
        conn.close()


@app.get("/products/{product_id}")
def get_product(product_id: str):
    conn = service.get_db_connection()
    try:
        product = service.get_product(conn, product_id)
        if product is None:
            raise HTTPException(status_code=404, detail="product not found")
        return product
    finally:
        conn.close()


@app.patch("/products/{product_id}/published")
def set_product_published(product_id: str, body: PublishRequest):
    conn = service.get_db_connection()
    try:
        return service.set_product_published(conn, product_id, body.published)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/rescrape")
def rescrape_product(product_id: str):
    # On-demand rescrape trigger for the cores backfill (migration 007,
    # scripts/backfill_core_ids.py) -- see service.queue_rescrape's
    # docstring. No request body: this republishes the product's own
    # {url, brand_id} onto whichever scrape queue its source_platform
    # maps to. Returns 200 with queued=False (not a 4xx/5xx) when the
    # platform isn't supported yet -- that's an expected, non-error
    # outcome a batch caller logs and moves past, not a request error.
    conn = service.get_db_connection()
    try:
        return service.queue_rescrape(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/discover-videos")
def discover_videos(product_id: str):
    # On-demand equivalent of a direct `aws lambda invoke
    # bowling-scraper-video-discovery --payload '{"product_ids": [...]}'`
    # -- see service.queue_video_discovery's docstring. No request body:
    # this always scopes to exactly this one product_id. Returns 200 with
    # queued=False (not a 4xx/5xx) when VIDEO_DISCOVERY_FUNCTION_NAME isn't
    # configured on this deployment -- an expected, non-error outcome,
    # same convention as POST /products/{id}/rescrape above.
    conn = service.get_db_connection()
    try:
        return service.queue_video_discovery(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.get("/url-discovery-targets")
def get_url_discovery_targets():
    # Static catalog backing the Batch Jobs tab's "Discover new balls"
    # buttons, one per URL_DISCOVERY_TARGETS entry -- see service.list_
    # url_discovery_targets's docstring. No conn: this is a plain dict,
    # not a DB read.
    return {"items": service.list_url_discovery_targets()}


@app.post("/url-discovery/{target}/run")
def run_url_discovery(target: str):
    # On-demand equivalent of a direct `aws lambda invoke
    # bowling-scraper-<brand>-url-discovery` -- see service.queue_url_
    # discovery's docstring. No request body: target is one of the keys
    # GET /url-discovery-targets above already returned. Returns 200 with
    # queued=False (not a 4xx/5xx) when that target's function-name env
    # var isn't configured on this deployment -- an expected, non-error
    # outcome, same convention as POST /products/{id}/discover-videos.
    try:
        return service.queue_url_discovery(target)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/admin/refresh-video-stats")
def refresh_video_stats(limit: Optional[int] = Query(None, gt=0)):
    # On-demand equivalent of a direct `aws lambda invoke
    # bowling-scraper-video-discovery --payload '{"refresh_stats": true}'`
    # -- see service.queue_video_stats_refresh's docstring. Catalog-wide
    # by design (no path param): unlike discover-videos above, there's no
    # single product this scopes to -- VideoDiscoveryFunction itself picks
    # which product_videos rows are most overdue for a refresh. Optional
    # ?limit= caps how many rows get re-pulled in this one invocation;
    # omitted, VideoDiscoveryFunction falls back to its own
    # DEFAULT_REFRESH_STATS_LIMIT. No conn/LookupError handling needed --
    # unlike discover-videos, there's no product_id to validate.
    return service.queue_video_stats_refresh(limit)


@app.patch("/products/{product_id}/images/{image_id}")
def update_product_image(product_id: str, image_id: str, body: ImageUpdateRequest):
    # Per-image visibility/thumbnail toggles (migration 010) -- see
    # service.update_product_image's docstring, in particular why
    # is_thumbnail=True is handled as an atomic "unset every other image
    # on this product, then set this one" operation rather than a bare
    # column write. Distinct from PATCH /products/{id}/published above --
    # that flag controls whether the PRODUCT is visible to the consumer
    # site at all; this one controls whether one specific IMAGE is shown
    # once the product itself is visible.
    conn = service.get_db_connection()
    try:
        return service.update_product_image(conn, product_id, image_id, body.is_visible, body.is_thumbnail)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


class StatusOverrideRequest(BaseModel):
    status: Optional[Literal["current", "retired"]] = None
    note: Optional[str] = None


@app.patch("/products/{product_id}/status-override")
def set_status_override(product_id: str, body: StatusOverrideRequest):
    # Runbook 6fs (migration 059): a status that re-scrapes can't flip.
    # status null clears the override.
    conn = service.get_db_connection()
    try:
        return service.set_status_override(conn, product_id, body.status, body.note)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()


@app.patch("/products/{product_id}/plotter-position")
def set_plotter_position(product_id: str, body: PlotterPositionRequest):
    # Writes the AUTHORITATIVE oil/motion chart position (migration 011,
    # digitized from Brunswick's own published Ball Motion Comparison
    # Chart) -- see service.set_plotter_position's docstring. Built for
    # scripts/backfill_plotter_chart_positions.py's one-time matching
    # pass, but works for a manual correction too. 422 (not 404) on an
    # out-of-range value -- psycopg2 surfaces migration 011's own CHECK
    # constraint violation as a real database error, distinct from the
    # 404 a genuinely missing product_id gets.
    conn = service.get_db_connection()
    try:
        return service.set_plotter_position(conn, product_id, body.oil_rating, body.motion_rating, body.source)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        # psycopg2's CheckViolation for an out-of-range rating -- caught
        # broadly (not a specific psycopg2 import) since app.py otherwise
        # has no direct psycopg2 dependency, same pattern as this file's
        # other routes that only ever expect LookupError/ValueError from
        # service.py and treat anything else as a genuine 500 -- except
        # here an out-of-range rating is a real, expected caller mistake
        # (migration 011's CHECK constraint doing its job), worth a 422
        # rather than a bare 500.
        if "check constraint" in str(e).lower() or "products_oil_rating_range" in str(e) or "products_motion_rating_range" in str(e):
            raise HTTPException(status_code=422, detail="oil_rating must be 1-16 and motion_rating must be 1-18")
        raise
    finally:
        conn.close()


@app.post("/products/{product_id}/images/reorder")
def reorder_product_images(product_id: str, body: ImageReorderRequest):
    # Whole-list reorder, not incremental swap endpoints -- see
    # service.reorder_product_images' docstring for why (sidesteps two
    # concurrent partial-swap calls racing each other). No 404 case: an id
    # in image_ids that doesn't belong to product_id is silently ignored
    # rather than erroring, same reasoning as that function's docstring.
    conn = service.get_db_connection()
    try:
        return service.reorder_product_images(conn, product_id, body.image_ids)
    finally:
        conn.close()


@app.post("/admin/backfill-last-video-discovery-at")
def backfill_last_video_discovery_at():
    # One-off correction for migration 005's unbackfilled column -- see
    # service.backfill_last_video_discovery_at's docstring for the full
    # story (a real ~57-product count mismatch this project found live).
    # No request body, no path param: this is catalog-wide by design, not
    # per-product like rescrape/refresh-video-summary above -- there's no
    # per-product decision to make here, just "fill in every row that's
    # missing it". Safe to call more than once (idempotent, see docstring).
    conn = service.get_db_connection()
    try:
        return service.backfill_last_video_discovery_at(conn)
    finally:
        conn.close()


@app.post("/admin/backfill-finish-categories")
def backfill_finish_categories():
    # Populates products.finish_category (migration 035) from the raw
    # factory_finish text every scraper already captures -- see
    # service.backfill_finish_categories and service.classify_factory_
    # finish's docstrings, and migration 035's header comment, for the
    # full "are we capturing the finish for these balls?" story (Al,
    # 2026-09-12). No request body, no path param: catalog-wide by
    # design, same shape as backfill-last-video-discovery-at above.
    # Safe to call more than once -- re-running after a classifier logic
    # change intentionally re-classifies every row (see that function's
    # docstring for why this one doesn't use a NULL-only guard).
    conn = service.get_db_connection()
    try:
        return service.backfill_finish_categories(conn)
    finally:
        conn.close()


@app.post("/admin/backfill-article-slugs")
def backfill_article_slugs():
    # Populates product_articles.slug (migration 036) for already-
    # approved rows that predate that migration -- see service.
    # backfill_article_slugs/generate_unique_article_slug's docstrings
    # and 036_product_articles_slug.sql's header comment for the full
    # "make the slugs human readable" story (Al, 2026-09-13). No
    # request body, no path param: catalog-wide by design, same shape
    # as backfill-finish-categories above. Unlike that one, THIS is
    # NULL-only and safe to re-run purely because each run only shrinks
    # the backlog -- a slug, once set, is never overwritten (see that
    # function's docstring on why a changing slug would break external
    # links/the 301-redirect mapping).
    conn = service.get_db_connection()
    try:
        return service.backfill_article_slugs(conn)
    finally:
        conn.close()


@app.post("/admin/dedupe-price-sources")
def dedupe_price_sources():
    # One-off cleanup for a real duplication bug -- Al: "there are
    # duplicates now, the ones before having the baseurl and now the ones
    # that have it... same record just has different link." See
    # service.dedupe_product_price_sources' docstring for the root cause
    # (a price_sites row's base_url getting filled in after some
    # candidates were already discovered without it) and merge logic.
    # No request body, no path param: catalog-wide by design, same shape
    # as backfill-last-video-discovery-at below. Idempotent -- safe to
    # call again if it's ever needed after another run of discovery.
    conn = service.get_db_connection()
    try:
        return service.dedupe_product_price_sources(conn)
    finally:
        conn.close()


@app.post("/admin/backfill-estimated-plotter-positions")
def backfill_estimated_plotter_positions():
    # One-time (idempotent, safe to re-run) catalog-wide backfill for
    # every product with no plotter position yet -- see service.backfill_
    # estimated_plotter_positions' docstring. Al's own ask after the
    # estimate was being recomputed live on every plotter API call:
    # "back fill the values once in the DB". No request body, no path
    # param: catalog-wide by design, same shape as backfill-last-video-
    # discovery-at above. Run this once after migration 012 deploys, then
    # each scraper's own estimate-on-scrape hook keeps new products
    # covered from here on.
    conn = service.get_db_connection()
    try:
        return service.backfill_estimated_plotter_positions(conn)
    finally:
        conn.close()


@app.post("/admin/reestimate-plotter-positions")
def reestimate_plotter_positions():
    # One-time (idempotent, safe to re-run) catalog-wide re-run of the
    # CURRENT estimate_oil_motion formula over every product still marked
    # oil_motion_source='estimated' -- see service.reestimate_plotter_
    # positions' docstring. Al: "i feel like it is way off for most
    # balls". Run this once right after a formula-constant fix deploys;
    # unlike backfill-estimated-plotter-positions above (which only ever
    # fills a still-NULL position), this OVERWRITES existing estimates so
    # products estimated under an old, worse formula actually get fixed
    # rather than staying wrong forever. Never touches 'chart'/'manual'
    # positions. No request body, no path param: catalog-wide by design.
    conn = service.get_db_connection()
    try:
        return service.reestimate_plotter_positions(conn)
    finally:
        conn.close()


@app.post("/admin/backfill-netsuite-status")
def backfill_netsuite_status():
    # One-off correction for the MOTIV status bug -- see
    # service.backfill_netsuite_status's docstring and src/netsuite_
    # product_scraper/app.py's module docstring "REAL INCIDENT" section
    # for the full root-cause writeup (confirmed live: 202/202 MOTIV
    # products showed status='current' despite discovered_urls correctly
    # holding 374 'retired' entries). No request body, no path param:
    # catalog-wide by design, same shape as backfill-last-video-discovery-at
    # above. Safe to call more than once (idempotent, see docstring).
    conn = service.get_db_connection()
    try:
        return service.backfill_netsuite_status(conn)
    finally:
        conn.close()


@app.get("/cores")
def get_cores(
    brand_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    # The "other direction" view of core_name/core_type -- see
    # service.list_cores' docstring. One row per core (not per product),
    # with a product_count so a many-products-to-one-core case (this
    # table's whole reason for existing, per migration 007) is visible at
    # a glance instead of only inferable by noticing several Products-tab
    # rows share a core name.
    conn = service.get_db_connection()
    try:
        return {"items": service.list_cores(conn, brand_id=brand_id, search=search, limit=limit, offset=offset)}
    finally:
        conn.close()


@app.get("/cores/{core_id}")
def get_core(core_id: str):
    conn = service.get_db_connection()
    try:
        core = service.get_core(conn, core_id)
        if core is None:
            raise HTTPException(status_code=404, detail="core not found")
        return core
    finally:
        conn.close()


@app.get("/coverstocks")
def get_coverstocks(
    brand_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    # Same "other direction" view as GET /cores, one migration later
    # (008) -- see service.list_coverstocks' docstring. One row per
    # coverstock (not per product), with a product_count so a
    # many-products-to-one-coverstock case is visible at a glance instead
    # of only inferable by noticing several Products-tab rows share a
    # coverstock name.
    conn = service.get_db_connection()
    try:
        return {"items": service.list_coverstocks(conn, brand_id=brand_id, search=search, limit=limit, offset=offset)}
    finally:
        conn.close()


@app.get("/coverstocks/{coverstock_id}")
def get_coverstock(coverstock_id: str):
    conn = service.get_db_connection()
    try:
        coverstock = service.get_coverstock(conn, coverstock_id)
        if coverstock is None:
            raise HTTPException(status_code=404, detail="coverstock not found")
        return coverstock
    finally:
        conn.close()


@app.get("/categories")
def get_categories():
    # Learn-site content taxonomy (migration 031) -- see
    # service.list_categories' docstring. Small/static, no filters or
    # pagination needed like /cores and /coverstocks above.
    conn = service.get_db_connection()
    try:
        return {"items": service.list_categories(conn)}
    finally:
        conn.close()


def _raise_if_duplicate_slug(e: Exception):
    # categories.slug's unique constraint (migration 031) -- psycopg2's
    # UniqueViolation, matched on its message for the same no-direct-
    # psycopg2-import reason as set_plotter_position's CHECK handling.
    if "categories_slug_key" in str(e) or "duplicate key" in str(e).lower():
        raise HTTPException(status_code=409, detail="Another category already uses that slug.")


@app.post("/categories")
def create_category(body: CategoryCreateRequest):
    # Categories management (migration 037) -- see service.create_category.
    conn = service.get_db_connection()
    try:
        return service.create_category(
            conn, body.name, slug=body.slug, description=body.description,
            parent_id=body.parent_id, product_type=body.product_type,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        _raise_if_duplicate_slug(e)
        raise
    finally:
        conn.close()


@app.patch("/categories/{category_id}")
def update_category(category_id: str, body: CategoryUpdateRequest):
    parent_id = body.parent_id if "parent_id" in body.model_fields_set else service._UNSET
    conn = service.get_db_connection()
    try:
        return service.update_category(
            conn, category_id, name=body.name, slug=body.slug, description=body.description,
            product_type=body.product_type, parent_id=parent_id,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        # Only cycle / empty-slug rejections reach here -- both are "this
        # change isn't allowed", not a malformed request.
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        _raise_if_duplicate_slug(e)
        raise
    finally:
        conn.close()


@app.delete("/categories/{category_id}")
def delete_category(category_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_category(conn, category_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    finally:
        conn.close()


@app.post("/categories/reorder")
def reorder_categories(body: CategoryReorderRequest):
    conn = service.get_db_connection()
    try:
        return service.reorder_categories(conn, body.parent_id, body.ordered_ids)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


# --- Learn videos (migration 038) -- admin-added YouTube videos filed under
# a category, transcribed by the Pi fetcher. See service.create_learn_video.

@app.get("/learn-videos")
def list_learn_videos(
    category_id: Optional[str] = Query(None),
    transcript_status: Optional[str] = Query(None, description="awaiting | retrying | ready | unavailable"),
    needs_transcript: bool = Query(False, description="The Pi fetcher's query: never-attempted videos, oldest first"),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    conn = service.get_db_connection()
    try:
        return {"items": service.list_learn_videos(
            conn, category_id=category_id, transcript_status=transcript_status,
            needs_transcript=needs_transcript, limit=limit, offset=offset,
        )}
    finally:
        conn.close()


@app.get("/learn-videos/{learn_video_id}")
def get_learn_video(learn_video_id: str):
    conn = service.get_db_connection()
    try:
        video = service.get_learn_video(conn, learn_video_id)
        if video is None:
            raise HTTPException(status_code=404, detail="learn video not found")
        return video
    finally:
        conn.close()


@app.post("/learn-videos")
def create_learn_video(body: LearnVideoCreateRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.create_learn_video(conn, body.url, body.category_id, added_by=caller["resolved_by"])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        # Unparseable link (422) vs already added (409) -- told apart by
        # the one message create_learn_video raises for a duplicate.
        status = 409 if "already added" in str(e) else 422
        raise HTTPException(status_code=status, detail=str(e))
    finally:
        conn.close()


@app.patch("/learn-videos/{learn_video_id}")
def update_learn_video(learn_video_id: str, body: LearnVideoUpdateRequest):
    conn = service.get_db_connection()
    try:
        return service.update_learn_video(conn, learn_video_id, category_id=body.category_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.delete("/learn-videos/{learn_video_id}")
def delete_learn_video(learn_video_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_learn_video(conn, learn_video_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/learn-videos/{learn_video_id}/retry-transcript")
def retry_learn_video_transcript(learn_video_id: str):
    conn = service.get_db_connection()
    try:
        return service.retry_learn_video_transcript(conn, learn_video_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/articles/{article_id}/social-posts/generate")
def generate_article_social_posts(article_id: str):
    # Migration 042 -- synchronous, a few seconds (see the service docstring).
    conn = service.get_db_connection()
    try:
        return service.generate_article_social_posts(conn, article_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        # The model's reply didn't parse -- worth a retry, not a 500.
        raise HTTPException(status_code=502, detail=f"Couldn't generate posts, try again: {e}")
    finally:
        conn.close()


@app.patch("/articles/{article_id}/social-posts")
def update_article_social_posts(article_id: str, body: ArticleSocialPostsUpdateRequest):
    conn = service.get_db_connection()
    try:
        return service.update_article_social_posts(conn, article_id, body.social_posts)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- Announcement posts + images (migration 048, runbook 6dd) ----------
# For new balls with a manufacturer description but no article yet. Posts
# are synchronous (one Haiku call); images are fire-and-forget (poll GET).
# 409 = no description / a job already running; 502 = model reply didn't parse.

class ProductAnnouncementPostsUpdateRequest(BaseModel):
    social_posts: dict


def _announcement_call(fn):
    conn = service.get_db_connection()
    try:
        return fn(conn)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        msg = str(e)
        if msg.startswith("Bedrock response"):
            raise HTTPException(status_code=502, detail=f"Couldn't generate posts, try again: {msg}")
        raise HTTPException(status_code=409, detail=msg)
    finally:
        conn.close()


@app.get("/products/{product_id}/announcement")
def get_product_announcement(product_id: str):
    return _announcement_call(lambda conn: service.get_product_announcement(conn, product_id))


@app.post("/products/{product_id}/announcement/posts/generate")
def generate_product_announcement_posts(product_id: str):
    return _announcement_call(lambda conn: service.generate_product_announcement_posts(conn, product_id))


@app.patch("/products/{product_id}/announcement/posts")
def update_product_announcement_posts(product_id: str, body: ProductAnnouncementPostsUpdateRequest):
    return _announcement_call(lambda conn: service.update_product_announcement_posts(conn, product_id, body.social_posts))


@app.post("/products/{product_id}/announcement/images/generate")
def generate_product_announcement_images(product_id: str):
    return _announcement_call(lambda conn: service.queue_announcement_images(conn, product_id))


@app.get("/social/new-balls")
def list_new_balls_for_social(days: int = 60):
    return _announcement_call(lambda conn: service.list_new_balls_for_social(conn, days))


# --- Brand stores: lineups + brand_art tasks (migration 058, runbook 6fq) ---
# Same error mapping as the announcement routes: 404 not found, 409 a run
# is already going or the edit is invalid.

class BrandStoreUpdateRequest(BaseModel):
    params: Optional[dict] = None
    enabled: Optional[bool] = None


class BrandStoreRerunRequest(BaseModel):
    slots: Optional[list[str]] = None


class BrandLineBallRequest(BaseModel):
    product_id: str


@app.get("/brand-stores")
def list_brand_stores():
    return _announcement_call(lambda conn: service.list_brand_stores(conn))


@app.get("/brand-stores/{task_id}")
def get_brand_store(task_id: str):
    return _announcement_call(lambda conn: service.get_brand_store(conn, task_id))


@app.patch("/brand-stores/{task_id}")
def update_brand_store(task_id: str, body: BrandStoreUpdateRequest):
    return _announcement_call(lambda conn: service.update_brand_store(conn, task_id, body.params, body.enabled))


@app.post("/brand-stores/{task_id}/rerun")
def rerun_brand_store(task_id: str, body: Optional[BrandStoreRerunRequest] = None):
    return _announcement_call(lambda conn: service.queue_brand_art_rerun(conn, task_id, body.slots if body else None))


# Runbook 6gq: every redraw is a preview until Al approves it.
@app.post("/brand-stores/{task_id}/slots/{slot_key}/approve")
def approve_brand_art_preview(task_id: str, slot_key: str):
    return _announcement_call(lambda conn: service.approve_brand_art_preview(conn, task_id, slot_key))


@app.post("/brand-stores/{task_id}/slots/{slot_key}/reject")
def reject_brand_art_preview(task_id: str, slot_key: str):
    return _announcement_call(lambda conn: service.reject_brand_art_preview(conn, task_id, slot_key))


@app.post("/brand-lines/{line_id}/balls")
def add_ball_to_brand_line(line_id: str, body: BrandLineBallRequest):
    return _announcement_call(lambda conn: service.add_ball_to_line(conn, line_id, body.product_id))


@app.delete("/brand-lines/{line_id}/balls/{product_id}")
def remove_ball_from_brand_line(line_id: str, product_id: str):
    return _announcement_call(lambda conn: service.remove_ball_from_line(conn, line_id, product_id))


# --- In-store signage (migration 045, runbook 6cn) ---------------------
# Generate / Animate / Render are fire-and-forget (the jobs take 1-5 min);
# poll GET .../signage for status. 409 = a job is running or a step is out
# of order; 400 = not a ball article.

def _signage_call(fn):
    conn = service.get_db_connection()
    try:
        return fn(conn)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    finally:
        conn.close()


@app.get("/articles/{article_id}/signage")
def get_article_signage(article_id: str):
    return _signage_call(lambda conn: service.get_article_signage(conn, article_id))


@app.post("/articles/{article_id}/signage/generate")
def generate_article_signage(article_id: str, body: Optional[ArticleSignageGenerateRequest] = None):
    source = body.source if body else "action_shot"
    return _signage_call(lambda conn: service.queue_signage_stills(conn, article_id, source))


@app.post("/articles/{article_id}/signage/animate")
def animate_article_signage(article_id: str):
    return _signage_call(lambda conn: service.queue_signage_animate(conn, article_id))


@app.post("/articles/{article_id}/signage/render")
def render_article_signage(article_id: str):
    return _signage_call(lambda conn: service.queue_signage_render(conn, article_id))


@app.patch("/articles/{article_id}/signage")
def update_article_signage(article_id: str, body: ArticleSignageUpdateRequest, caller: dict = Depends(get_caller)):
    return _signage_call(lambda conn: service.update_article_signage(
        conn, article_id, selected_still_key=body.selected_still_key, tagline=body.tagline,
        approved=body.approved, approved_by=caller["resolved_by"]))


@app.post("/learn-videos/{learn_video_id}/generate-article")
def generate_learn_video_article(learn_video_id: str, body: LearnVideoGenerateArticleRequest = None):
    # Generate Article (migration 040) -- async, like the product routes;
    # poll GET /learn-videos for article_generation_started_at clearing.
    conn = service.get_db_connection()
    try:
        return service.queue_learn_video_article_generation(conn, learn_video_id, mode=(body.mode if body else "both"))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        status = 422 if "Unknown mode" in str(e) else 409
        raise HTTPException(status_code=status, detail=str(e))
    finally:
        conn.close()


@app.post("/learn-videos/{learn_video_id}/manual-transcript")
def set_manual_learn_video_transcript(learn_video_id: str, body: LearnVideoManualTranscriptRequest):
    # Admin "Paste transcript" fallback (migration 039).
    conn = service.get_db_connection()
    try:
        return service.set_manual_learn_video_transcript(conn, learn_video_id, body.transcript)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/learn-videos/{learn_video_id}/transcript")
def submit_learn_video_transcript(learn_video_id: str, body: TranscriptSubmitRequest):
    # The Pi fetcher's write-back (scripts/home_transcript_fetcher.py),
    # same body as POST /video-candidates/{id}/transcript.
    conn = service.get_db_connection()
    try:
        return service.submit_learn_video_transcript(conn, learn_video_id, body.transcript, body.transcript_note)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/refresh-video-summary")
def refresh_video_summary(product_id: str):
    # On-demand counterpart to video_summarizer's automatic rollup
    # regeneration (see service.refresh_video_reviews_rollup's docstring)
    # -- for backfilling products whose videos were summarized before this
    # endpoint existed, or re-running after a manual reassign/delete
    # changed which videos count as approved. No request body: this
    # regenerates from whatever's currently approved+summarized, nothing
    # to configure per call.
    conn = service.get_db_connection()
    try:
        return service.refresh_video_reviews_rollup(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- Video candidates (YouTube content enrichment) ---
# Same approve/reject shape as /review-queue above; see service.py's
# "Video candidates" section for why this is its own table/workflow rather
# than reusing review_queue's endpoints.

@app.get("/video-candidates")
def get_video_candidates(
    status: str = Query("pending"),
    product_id: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    # status="all" -- new sentinel for the product detail view's Videos
    # section (see admin-site's loadProductDetailInto and service.
    # list_video_candidates' docstring): shows a product's candidates
    # across every status at once rather than one at a time, which is
    # what actually surfaces a bad approve/auto-approve (e.g. Al's Combat
    # Solid report -- videos approved for it that are really for the
    # Combat/Combat Hybrid siblings). Every other caller of this route is
    # unaffected -- "pending" (the existing default) and any other literal
    # status value still filter exactly as before.
    #
    # sort -- Al: "can we make the video candidates tab sortable by
    # published, ascending and descending." "published_asc"/
    # "published_desc" only (see service._VIDEO_CANDIDATE_SORT_ORDER_BY);
    # anything else (including the default None) falls back to the
    # original match-confidence ordering, same permissive
    # unrecognized-value handling as GET /products' own sort param.
    query_status = None if status == "all" else status
    conn = service.get_db_connection()
    try:
        items = service.list_video_candidates(conn, status=query_status, product_id=product_id, sort=sort, limit=limit, offset=offset)
        pending_count = service.get_pending_video_count(conn) if status == "pending" else None
        return {"items": items, "pending_count": pending_count}
    finally:
        conn.close()


@app.get("/video-candidates/{video_id}")
def get_video_candidate(video_id: str):
    conn = service.get_db_connection()
    try:
        item = service.get_video_candidate(conn, video_id)
        if item is None:
            raise HTTPException(status_code=404, detail="product_videos item not found")
        return item
    finally:
        conn.close()


@app.post("/video-candidates/{video_id}/approve")
def approve_video_candidate(video_id: str, body: ApproveRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.approve_video_candidate(conn, video_id, body.resolved_by or caller["resolved_by"])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/video-candidates/{video_id}/reject")
def reject_video_candidate(video_id: str, body: RejectRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.reject_video_candidate(conn, video_id, body.resolved_by or caller["resolved_by"], body.reason)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/video-candidates/{video_id}/restore")
def restore_video_candidate(video_id: str):
    # Undo for a mistaken approve/reject -- Al: "it appears if i
    # accidentally reject a video i can not undo that action". No request
    # body (same as DELETE below) -- see service.restore_video_candidate's
    # docstring for why there's no resolved_by to attribute here.
    conn = service.get_db_connection()
    try:
        return service.restore_video_candidate(conn, video_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/video-candidates/{video_id}/reassign")
def reassign_video_candidate(video_id: str, body: ReassignRequest):
    # Correction tool for score_match's known false-positive shape (see
    # service.reassign_video_candidate's docstring) -- e.g. a video for
    # "Storm Absolute Power" that landed on the "Storm Absolute" product.
    # Copies (or merges) the content onto the target product and leaves a
    # rejected tombstone at the origin so it can't resurface there on the
    # next rescan.
    conn = service.get_db_connection()
    try:
        return service.reassign_video_candidate(conn, video_id, body.product_id, body.resolved_by)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.delete("/video-candidates/{video_id}")
def delete_video_candidate(video_id: str):
    # Hard delete, distinct from /reject -- see
    # service.delete_video_candidate's docstring. Mainly the cleanup step
    # for the duplicate a reassign can surface (two products each with
    # their own row for the same YouTube video).
    conn = service.get_db_connection()
    try:
        return service.delete_video_candidate(conn, video_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/video-candidates/{video_id}/transcript")
def submit_video_transcript(video_id: str, body: TranscriptSubmitRequest):
    # Entry point for scripts/home_transcript_fetcher.py -- a transcript
    # fetched from outside AWS entirely (a residential connection) gets
    # published into the exact same VideoTranscriptResultQueue
    # video_transcript_fetcher uses, so video_summarizer treats it
    # identically either way. See service.submit_video_transcript's
    # docstring for why this exists: YouTube's caption-fetch behavior was
    # confirmed identical (blocked) from both a VPC and non-VPC Lambda this
    # session, but works from a residential IP.
    conn = service.get_db_connection()
    try:
        return service.submit_video_transcript(conn, video_id, body.transcript, body.transcript_note)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/admin/transcript-fetcher-heartbeat")
def transcript_fetcher_heartbeat(body: TranscriptFetcherHeartbeatRequest):
    # Entry point for scripts/home_transcript_fetcher.py's run() (both the
    # plain-HTTP and Playwright-based Pi scripts share this call, see that
    # module's docstring) -- called once, right after a daily cron run
    # finishes, purely so admin-spa's Dashboard can show "last Pi run"
    # instead of Al having to remember the schedule or SSH in to check
    # (032_transcript_fetcher_runs.sql, service.record_transcript_
    # fetcher_run's docstring has the full incident this answers). No
    # LookupError/ValueError handling needed -- this is a plain insert,
    # nothing to look up or validate beyond Pydantic's own type checking.
    conn = service.get_db_connection()
    try:
        return service.record_transcript_fetcher_run(
            conn, body.fetcher_name, body.total, body.got_transcript, body.no_captions, body.errors,
        )
    finally:
        conn.close()


@app.get("/price-sites")
def list_price_sites():
    conn = service.get_db_connection()
    try:
        return {"items": service.list_price_sites(conn)}
    finally:
        conn.close()


@app.post("/price-sites")
def create_price_site(body: PriceSiteCreateRequest):
    conn = service.get_db_connection()
    try:
        return service.create_price_site(
            conn, body.name, body.search_url_template, body.result_link_selector,
            body.default_css_selector, body.notes,
            fetch_method=body.fetch_method, api_provider=body.api_provider, base_url=body.base_url,
        )
    finally:
        conn.close()


@app.patch("/price-sites/{site_id}")
def update_price_site(site_id: str, body: PriceSiteUpdateRequest):
    conn = service.get_db_connection()
    try:
        return service.update_price_site(
            conn, site_id, name=body.name, search_url_template=body.search_url_template,
            result_link_selector=body.result_link_selector, default_css_selector=body.default_css_selector,
            notes=body.notes, is_active=body.is_active,
            fetch_method=body.fetch_method, api_provider=body.api_provider, base_url=body.base_url,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.delete("/price-sites/{site_id}")
def delete_price_site(site_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_price_site(conn, site_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- Blocked video channels (competitor-channel filter for bowlerdepot_video_sync) ---

@app.get("/blocked-channels")
def get_blocked_channels():
    conn = service.get_db_connection()
    try:
        return {"items": service.list_blocked_channels(conn)}
    finally:
        conn.close()


@app.post("/blocked-channels")
def create_blocked_channel(body: BlockedChannelCreateRequest):
    conn = service.get_db_connection()
    try:
        return service.create_blocked_channel(conn, body.channel_title, body.note)
    finally:
        conn.close()


@app.delete("/blocked-channels/{channel_id}")
def delete_blocked_channel(channel_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_blocked_channel(conn, channel_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- Manual seed URLs (orphan-page catch for url_discovery Lambdas -- see
# 027_manual_seed_urls.sql's header comment for the real Storm Equinox
# incident this exists for) ---

@app.get("/manual-seed-urls")
def get_manual_seed_urls():
    conn = service.get_db_connection()
    try:
        return {"items": service.list_manual_seed_urls(conn)}
    finally:
        conn.close()


@app.post("/manual-seed-urls")
def create_manual_seed_url(body: ManualSeedUrlCreateRequest):
    conn = service.get_db_connection()
    try:
        return service.create_manual_seed_url(conn, body.brand_id, body.url, body.note)
    finally:
        conn.close()


@app.delete("/manual-seed-urls/{seed_id}")
def delete_manual_seed_url(seed_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_manual_seed_url(conn, seed_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- Price sources (auto-discovered retailer URLs) ---
# Same approve/reject/restore shape as /video-candidates above -- see
# service.py's "Price tracking" section header comment for why: Al's
# final choice was to mirror that exact review workflow rather than
# auto-track a discovered match immediately.

@app.get("/price-sources")
def get_price_sources(
    status: str = Query("pending"),
    product_id: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    # status="all" sentinel, same as GET /video-candidates above.
    query_status = None if status == "all" else status
    conn = service.get_db_connection()
    try:
        items = service.list_price_sources(conn, status=query_status, product_id=product_id, limit=limit, offset=offset)
        pending_count = service.get_pending_price_source_count(conn) if status == "pending" else None
        return {"items": items, "pending_count": pending_count}
    finally:
        conn.close()


@app.post("/price-sources/{source_id}/approve")
def approve_price_source(source_id: str, body: ApproveRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.approve_price_source(conn, source_id, body.resolved_by or caller["resolved_by"])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/price-sources/{source_id}/reject")
def reject_price_source(source_id: str, body: RejectRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.reject_price_source(conn, source_id, body.resolved_by or caller["resolved_by"], body.reason)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/price-sources/{source_id}/restore")
def restore_price_source(source_id: str):
    # Undo for a mistaken approve/reject, built in from the start (unlike
    # product_videos, where this only got added after Al hit the gap
    # live) -- see service.restore_price_source's docstring.
    conn = service.get_db_connection()
    try:
        return service.restore_price_source(conn, source_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.get("/products/{product_id}/price-sources")
def list_product_price_sources(product_id: str, status: str = Query("all")):
    # status="all" (the default here, unlike GET /price-sources above) --
    # the product detail view wants to see pending/approved/rejected
    # together by default, same reasoning as GET /video-candidates'
    # product-scoped case (see service.list_product_price_sources'
    # docstring).
    query_status = None if status == "all" else status
    conn = service.get_db_connection()
    try:
        return {"items": service.list_product_price_sources(conn, product_id, status=query_status)}
    finally:
        conn.close()


@app.post("/products/{product_id}/price-sources")
def create_product_price_source(product_id: str, body: ProductPriceSourceCreateRequest):
    # Manual-override path -- see service.create_product_price_source's
    # docstring. Immediately approved (source='manual'), not a candidate
    # to review.
    conn = service.get_db_connection()
    try:
        return service.create_product_price_source(
            conn, product_id, body.price_site_id, body.product_url, body.css_selector, body.resolved_by,
            external_product_id=body.external_product_id,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.patch("/price-sources/{source_id}")
def update_product_price_source(source_id: str, body: ProductPriceSourceUpdateRequest):
    conn = service.get_db_connection()
    try:
        return service.update_product_price_source(
            conn, source_id, product_url=body.product_url, css_selector=body.css_selector,
            is_active=body.is_active,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.delete("/price-sources/{source_id}")
def delete_product_price_source(source_id: str):
    conn = service.get_db_connection()
    try:
        return service.delete_product_price_source(conn, source_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.get("/products/{product_id}/price-history")
def get_price_history(product_id: str, days: int = Query(90, gt=0)):
    # Read side for charting -- see service.get_price_history's docstring.
    # Returns every APPROVED source (for a legend) plus the raw history
    # rows, across all of them at once, so the admin UI can draw one line
    # per source without N separate calls.
    conn = service.get_db_connection()
    try:
        return service.get_price_history(conn, product_id, days=days)
    finally:
        conn.close()


@app.get("/products/{product_id}/sku-stock-history")
def get_sku_stock_history(product_id: str, days: int = Query(90, gt=0)):
    # Read side for per-SKU quantity charting (017_price_tracking_sku_
    # stock.sql) -- see service.get_sku_stock_history's docstring. Al:
    # "for the instock i was refering to actual number of each sku
    # instock." Returns this product's own SKUs (for a legend) plus the
    # raw quantity readings, across all of them at once, same shape as
    # price-history immediately above.
    conn = service.get_db_connection()
    try:
        return service.get_sku_stock_history(conn, product_id, days=days)
    finally:
        conn.close()


@app.post("/products/{product_id}/discover-price-sources")
def discover_price_sources(product_id: str):
    # On-demand "search for price sources" trigger, mirroring discover-
    # videos above -- see service.queue_price_discovery's docstring. No
    # request body: always scopes to exactly this one product_id.
    conn = service.get_db_connection()
    try:
        return service.queue_price_discovery(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/admin/discover-all-price-sources")
def discover_all_price_sources(limit: Optional[int] = Query(None, gt=0), scrape_only: bool = Query(False)):
    # Catalog-wide equivalent of discover-price-sources above -- same
    # shape as /admin/refresh-video-stats. See
    # service.queue_price_discovery_batch's docstring. scrape_only=true
    # skips BowlerDepot ('api' fetch_method) for this run -- Al: "can we
    # not run the bowlerdepot price sources in this one, they have
    # inventory numbers too."
    return service.queue_price_discovery_batch(limit, scrape_only=scrape_only)


@app.post("/admin/sync-bowlerdepot-reconciliation")
def sync_bowlerdepot_reconciliation():
    # On-demand "sync BowlerDepot matches now" trigger -- real incident,
    # Al: "we just added some balls that are in this project to the
    # bowlerdepot.com and the prices aren't being found," then "maybe it
    # is the bowlerdepot_reconciliation that hasn't run" once we traced
    # discover-all-price-sources above back to depending entirely on an
    # unscheduled-manual-trigger-free daily job for its match data. See
    # service.queue_bowlerdepot_reconciliation's docstring for the full
    # root-cause writeup. No conn/product scoping -- same catalog-wide,
    # no-existence-check shape as /admin/refresh-video-stats.
    return service.queue_bowlerdepot_reconciliation()


@app.post("/products/{product_id}/check-price")
def check_price(product_id: str):
    # On-demand trigger for this product's approved price sources -- same
    # fire-and-forget shape as discover-videos above. See
    # service.queue_price_check's docstring.
    conn = service.get_db_connection()
    try:
        return service.queue_price_check(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/admin/check-all-prices")
def check_all_prices(limit: Optional[int] = Query(None, gt=0)):
    # Catalog-wide equivalent of check_price above -- same shape as
    # /admin/refresh-video-stats. See service.queue_price_check_batch's
    # docstring.
    return service.queue_price_check_batch(limit)


# --- Ball-review articles (022_product_articles.sql) -----------------------
# Same review-queue shape as /video-candidates and /price-sources above --
# reuses ApproveRequest/RejectRequest as-is rather than defining new request
# models, since the fields (resolved_by, optional reason) are identical.

@app.get("/articles")
def get_articles(
    status: str = Query("pending"),
    product_id: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
):
    # status=all (same convention as /video-candidates?status=all) returns
    # every status instead of filtering.
    query_status = None if status == "all" else status
    conn = service.get_db_connection()
    try:
        items = service.list_articles(conn, status=query_status, product_id=product_id, limit=limit, offset=offset)
        return {"items": items}
    finally:
        conn.close()


@app.get("/articles/{article_id}")
def get_article(article_id: str):
    conn = service.get_db_connection()
    try:
        item = service.get_article(conn, article_id)
        if item is None:
            raise HTTPException(status_code=404, detail="product_articles item not found")
        return item
    finally:
        conn.close()


@app.post("/articles/{article_id}/approve")
def approve_article(article_id: str, body: ApproveRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.approve_article(conn, article_id, body.resolved_by or caller["resolved_by"])
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/articles/{article_id}/reject")
def reject_article(article_id: str, body: RejectRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.reject_article(conn, article_id, body.resolved_by or caller["resolved_by"], body.reason)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.patch("/articles/{article_id}/bigcommerce-sync")
def set_article_bigcommerce_sync(article_id: str, body: ArticleBigcommerceSyncRequest):
    # Same PATCH-a-single-boolean shape as PATCH /products/{id}/published
    # above -- see service.set_article_bigcommerce_sync's docstring for
    # why this is its own lightweight toggle route rather than folded
    # into approve/reject.
    conn = service.get_db_connection()
    try:
        return service.set_article_bigcommerce_sync(conn, article_id, body.sync_to_bigcommerce)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/articles/{article_id}/sync-to-bigcommerce")
def sync_article_to_bigcommerce(article_id: str):
    # On-demand trigger, no request body -- mirrors POST /products/{id}/
    # discover-videos and POST /products/{id}/generate-article's shape.
    # See service.queue_article_sync's docstring for why this doesn't
    # re-check sync_to_bigcommerce/status/match_status itself.
    conn = service.get_db_connection()
    try:
        return service.queue_article_sync(conn, article_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/articles/{article_id}/resync-to-bigcommerce")
def resync_article_to_bigcommerce(article_id: str):
    # "Resync" button -- re-pushes an ALREADY-synced article's current
    # content (fresh body, fresh thumbnail_path attempt) onto its
    # existing BigCommerce post via an update rather than a new create.
    # Added right after the WebDAV Digest-auth fix made thumbnail_path
    # actually work: an article synced before that fix has no
    # thumbnail, and re-flagging it does nothing since it's already
    # synced (queue_article_sync's own invokee-side query excludes
    # anything already synced). See service.queue_article_resync's
    # docstring for the full reasoning and why this doesn't re-check
    # sync_to_bigcommerce/bowlerdepot_synced_at/match_status itself.
    conn = service.get_db_connection()
    try:
        return service.queue_article_resync(conn, article_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.get("/articles/{article_id}/image-candidates")
def get_article_image_candidates(article_id: str):
    # Every candidate 026_product_article_image_candidates.sql has stored
    # for this article (both variants, both providers together) -- the
    # Articles review tab's candidate picker fetches this alongside
    # get_article itself to render thumbnails for each shot. No 404 on an
    # empty list -- an article with no image candidates (images not
    # configured on this deployment, or every candidate failed) is a
    # normal state, same as get_article_image_candidates never needing to
    # check the article itself exists first (an unknown article_id just
    # yields an empty list here, same as list_video_candidates would for
    # an unknown product_id).
    conn = service.get_db_connection()
    try:
        items = service.list_article_image_candidates(conn, article_id)
        return {"items": items}
    finally:
        conn.close()


@app.post("/article-image-candidates/{candidate_id}/select")
def select_article_image_candidate(candidate_id: str, body: SelectImageCandidateRequest):
    # Top-level /article-image-candidates/{id}/... (not nested under
    # /articles/{article_id}/...) since the candidate_id alone is enough
    # to identify the row -- same "the specific ID is the addressable
    # resource" shape as /video-candidates/{id}/reassign, which also
    # doesn't nest under /products/{product_id}/....
    conn = service.get_db_connection()
    try:
        return service.select_article_image_candidate(conn, candidate_id, body.resolved_by)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.delete("/article-image-candidates/{candidate_id}")
def delete_article_image_candidate(candidate_id: str):
    # Al: "can we add support to delete unwanted ai generated images" --
    # see service.delete_article_image_candidate's own docstring for the
    # full story, including Al's own immediate follow-up ("make it so you
    # cant delete the one currently being used"), which is why is_selected
    # raises ValueError (422) here rather than this route succeeding.
    conn = service.get_db_connection()
    try:
        return service.delete_article_image_candidate(conn, candidate_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.get("/products/{product_id}/article-generation-status")
def article_generation_status(product_id: str):
    # 034_product_article_generation_status.sql -- Al: "images take
    # forever to get generated... is there a way to show the status in
    # the UI." Lightweight sibling of GET /products/{id} (which also
    # embeds this same status, see get_product's own comment) for
    # ProductDetailPage/ArticlesPage to poll every few seconds WHILE a
    # generation is in flight, without re-fetching that whole multi-join
    # product blob on every poll tick. No existence check on product_id
    # (unlike generate-article below) -- a status poll for a bogus id
    # just returns {"generating": false}, same as a real product with
    # nothing in flight; there's no meaningful 404 case here worth the
    # extra query.
    conn = service.get_db_connection()
    try:
        return service.get_article_generation_status(conn, product_id)
    finally:
        conn.close()


@app.post("/products/{product_id}/generate-article")
def generate_article(product_id: str):
    # On-demand "generate/regenerate article" trigger, mirroring discover-
    # videos/discover-price-sources above. No request body: always scopes
    # to exactly this one product_id. See service.queue_article_generation's
    # docstring for the product_id (singular)-vs-product_ids payload-shape
    # gotcha this route depends on getting right. mode defaults to "both"
    # here -- this route is unchanged from before the decoupled-regenerate
    # feature (see the two routes below) existed.
    conn = service.get_db_connection()
    try:
        return service.queue_article_generation(conn, product_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/regenerate-article-text")
def regenerate_article_text(product_id: str):
    # Decoupled text-only half of generate_article (Al: "can we decouple
    # the article and image regenerate") -- re-runs the Bedrock article-
    # text call but leaves whatever images/candidates already exist
    # completely untouched. See product_article_generator.app.
    # generate_article_for_product's own v7 docstring for exactly what
    # this does and doesn't touch; a LookupError here means either the
    # product itself doesn't exist (queue_article_generation's own
    # existence check) or -- surfaced as a 200 with generated=false,
    # reason="no_existing_article_to_regenerate", not a LookupError --
    # there's no existing article row for this product yet (the original
    # combined "Generate article" trigger above is the only path for a
    # brand-new article).
    conn = service.get_db_connection()
    try:
        return service.queue_article_generation(conn, product_id, mode="text")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/regenerate-article-images")
def regenerate_article_images(product_id: str):
    # Decoupled images-only half of generate_article -- skips the
    # Bedrock article-text call entirely and generates new image
    # candidates using the EXISTING article's text as prompt context
    # (see generate_article_for_product's own v7 docstring). Does not
    # reset the article's review status, following select_article_image_
    # candidate's own established precedent that changing an article's
    # images is a lightweight admin action, not a review/approve
    # workflow of its own.
    conn = service.get_db_connection()
    try:
        return service.queue_article_generation(conn, product_id, mode="images")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/regenerate-article-action-shot")
def regenerate_article_action_shot(product_id: str):
    # Single-variant sibling of regenerate_article_images above (Al:
    # "missing some product shots still. can we add the ability to just
    # generate a new product or action shot individually") -- same
    # decoupled-images-only behavior (existing article text untouched, no
    # review-status reset), but scoped to just the action_shot variant so
    # a still-good product_shot is never regenerated (or dislodged) just
    # to fill in a missing action_shot. See queue_article_generation's own
    # v8 docstring for exactly what mode="action_shot" sets.
    conn = service.get_db_connection()
    try:
        return service.queue_article_generation(conn, product_id, mode="action_shot")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/products/{product_id}/regenerate-article-product-shot")
def regenerate_article_product_shot(product_id: str):
    # Single-variant sibling of regenerate_article_images above -- see
    # regenerate_article_action_shot's own comment just above for the
    # full reasoning, mirrored here for product_shot.
    conn = service.get_db_connection()
    try:
        return service.queue_article_generation(conn, product_id, mode="product_shot")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


# --- User management (Cognito) ---
#
# Al: "can we add user management and a user group that has no access to
# user managment" -- see service.py's own "User management (Cognito)"
# section header comment for the full design (why Admins/Editors, not a
# third group; why this is the first route in this project ever gated
# on caller["role"]; the last-Admin lockout guard). No conn/get_db_
# connection() anywhere below -- these routes are pure Cognito calls,
# nothing here touches Postgres.


def _require_admin(caller: dict) -> None:
    """Thin HTTPException-raising wrapper around service.require_admin_role
    -- every route below calls this FIRST, before doing anything else
    (including before building a Cognito client), so an Editor's request
    never gets far enough to touch AWS at all."""
    try:
        service.require_admin_role(caller)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


def _cognito_client():
    """Builds one boto3 cognito-idp client per request -- see service.py's
    own header comment on why the /users functions take an already-built
    client as an argument instead of each constructing their own inline
    (unlike every other AWS-touching function in service.py)."""
    import boto3

    return boto3.client("cognito-idp")


class CreateUserRequest(BaseModel):
    email: str
    group: Literal["Admins", "Editors"]


class SetUserGroupRequest(BaseModel):
    group: Literal["Admins", "Editors"]


class SetUserEnabledRequest(BaseModel):
    enabled: bool


@app.get("/users")
def get_users(caller: dict = Depends(get_caller)):
    _require_admin(caller)
    user_pool_id = service.require_user_pool_id()
    return service.list_users(_cognito_client(), user_pool_id)


@app.post("/users")
def post_user(body: CreateUserRequest, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    user_pool_id = service.require_user_pool_id()
    try:
        return service.create_user(_cognito_client(), user_pool_id, body.email, body.group)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.patch("/users/{username}/group")
def patch_user_group(username: str, body: SetUserGroupRequest, caller: dict = Depends(get_caller)):
    # username is an email address (see service.create_user's own
    # docstring on why) -- the SPA must URL-encode the "@" itself
    # (encodeURIComponent), same as any other path segment containing
    # reserved characters.
    _require_admin(caller)
    user_pool_id = service.require_user_pool_id()
    try:
        return service.set_user_group(_cognito_client(), user_pool_id, username, body.group)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.patch("/users/{username}/enabled")
def patch_user_enabled(username: str, body: SetUserEnabledRequest, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    user_pool_id = service.require_user_pool_id()
    return service.set_user_enabled(_cognito_client(), user_pool_id, username, body.enabled)


@app.delete("/users/{username}")
def delete_user(username: str, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    user_pool_id = service.require_user_pool_id()
    try:
        return service.delete_user(_cognito_client(), user_pool_id, username)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))



# --- Partner API access management (runbook 6eg) ---
#
# Al: "is the access management and keys something we can add to the
# admin.bowleriq.com". Admins only, same _require_admin gate as /users,
# called before any AWS or DB access. See service.py's "Partner API access
# management" section for the two stores (the authorizer's secret + the
# partner_api_partners record) and why keys are returned once and never
# stored.


def _secrets_client():
    import boto3

    return boto3.client("secretsmanager")


def _logs_client():
    import boto3

    return boto3.client("logs")


class CreatePartnerRequest(BaseModel):
    name: str
    contact: Optional[str] = None
    notes: Optional[str] = None


class UpdatePartnerRequest(BaseModel):
    contact: Optional[str] = None
    notes: Optional[str] = None


@app.get("/partners")
def get_partners(caller: dict = Depends(get_caller)):
    _require_admin(caller)
    conn = service.get_db_connection()
    try:
        return service.list_partners(conn, _secrets_client())
    finally:
        conn.close()


@app.get("/partners/usage")
def get_partner_usage(caller: dict = Depends(get_caller)):
    # Separate from GET /partners so the list loads instantly and usage
    # (a Logs Insights query, a few seconds) fills in after.
    _require_admin(caller)
    try:
        return service.partner_usage(_logs_client())
    except (TimeoutError, RuntimeError) as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/partners")
def post_partner(body: CreatePartnerRequest, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    conn = service.get_db_connection()
    try:
        return service.create_partner(conn, _secrets_client(), body.name, body.contact, body.notes,
                                      created_by=caller.get("resolved_by"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/partners/{name}/rotate")
def post_partner_rotate(name: str, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    conn = service.get_db_connection()
    try:
        return service.rotate_partner_key(conn, _secrets_client(), name, rotated_by=caller.get("resolved_by"))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/partners/{name}/revoke")
def post_partner_revoke(name: str, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    conn = service.get_db_connection()
    try:
        return service.revoke_partner(conn, _secrets_client(), name, revoked_by=caller.get("resolved_by"))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.patch("/partners/{name}")
def patch_partner(name: str, body: UpdatePartnerRequest, caller: dict = Depends(get_caller)):
    _require_admin(caller)
    conn = service.get_db_connection()
    try:
        return service.update_partner_details(conn, name, body.contact, body.notes)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()



# --- Oil pattern catalog (runbook 6ej) ---
#
# Review flow like video candidates (any signed-in admin user): upload a
# sheet, let pattern_ingest read it, fix what oil_patterns.check flags,
# approve (published to the partner API) or reject. Logic in service.py.


def _s3_client():
    import boto3

    return boto3.client("s3")


def _lambda_client():
    import boto3

    return boto3.client("lambda")


class PatternUploadRequest(BaseModel):
    filename: str


class PatternRejectRequest(BaseModel):
    note: Optional[str] = None


@app.get("/patterns")
def get_patterns(
    review_status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    series: Optional[str] = Query(None),
    length: Optional[str] = Query(None, description="short | medium | long"),
    oil: Optional[str] = Query(None, description="light | medium | heavy"),
    ratio: Optional[str] = Query(None, description="flat | medium | house"),
    flag: Optional[str] = Query(None, description="Why it's pending: forward_drop | raise_brush | check_errors | read_failed | no_note"),
    sort: Optional[str] = Query(None, description="attention | updated | name | length | volume | ratio"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    length_min: Optional[float] = Query(None),
    length_max: Optional[float] = Query(None),
    oil_min: Optional[float] = Query(None, description="Total volume, mL"),
    oil_max: Optional[float] = Query(None),
    ratio_min: Optional[float] = Query(None),
    ratio_max: Optional[float] = Query(None),
):
    # Runbook 6ev: filters, sort and paging for the ~1,340 patterns; 6ew: slider ranges.
    conn = service.get_db_connection()
    try:
        return service.list_patterns(conn, review_status=review_status, search=search, source=source, category=category,
                                     series=series, length=length, oil=oil, ratio=ratio, flag=flag, sort=sort,
                                     limit=limit, offset=offset, length_min=length_min, length_max=length_max,
                                     oil_min=oil_min, oil_max=oil_max, ratio_min=ratio_min, ratio_max=ratio_max)
    finally:
        conn.close()


@app.post("/patterns")
def post_pattern(body: dict, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.create_pattern(conn, body, created_by=caller.get("resolved_by"))
    finally:
        conn.close()


@app.post("/patterns/uploads")
def post_pattern_upload(body: PatternUploadRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.create_pattern_upload(conn, _s3_client(), body.filename, created_by=caller.get("resolved_by"))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.get("/patterns/{pattern_id}")
def get_pattern(pattern_id: str):
    conn = service.get_db_connection()
    try:
        return service.get_pattern(conn, pattern_id, _s3_client())
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


@app.post("/patterns/{pattern_id}/extract")
def post_pattern_extract(pattern_id: str):
    conn = service.get_db_connection()
    try:
        return service.queue_pattern_extraction(conn, _lambda_client(), pattern_id)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.patch("/patterns/{pattern_id}")
def patch_pattern(pattern_id: str, body: dict):
    conn = service.get_db_connection()
    try:
        return service.update_pattern(conn, pattern_id, body)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/patterns/{pattern_id}/approve")
def post_pattern_approve(pattern_id: str, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.approve_pattern(conn, pattern_id, resolved_by=caller.get("resolved_by"))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    finally:
        conn.close()


@app.post("/patterns/{pattern_id}/reject")
def post_pattern_reject(pattern_id: str, body: PatternRejectRequest, caller: dict = Depends(get_caller)):
    conn = service.get_db_connection()
    try:
        return service.reject_pattern(conn, pattern_id, resolved_by=caller.get("resolved_by"), note=body.note)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    finally:
        conn.close()


handler = Mangum(app)
