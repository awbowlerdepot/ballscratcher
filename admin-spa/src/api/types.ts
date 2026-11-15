// Field names/shapes here mirror src/admin_api/service.py's actual
// query columns/dict keys as of the dashboard (GET /admin/dashboard)
// and products (GET /products) endpoints -- see that file in the main
// repo as the source of truth if these two drift apart.

export interface DashboardKpis {
  total_products: number;
  current_products: number;
  retired_products: number;
  missing_core: number;
  missing_coverstock: number;
  missing_skus: number;
  products_with_video: number;
  products_with_price_tracking: number;
  // Al: "can we add some data over time charts to the dashboard, maybe
  // total catalog adu over time" (predates the 2026-09-06 ADU->Daily
  // Movement rename -- same metric, see admin_api/service.py's
  // get_dashboard_summary docstring).
  total_catalog_daily_movement: number;
  // Approved product_videos rows with no transcript_note and no summary
  // yet -- genuinely stuck waiting on the Pi's next cron run (see
  // TranscriptFetcherLastRun below). 032_transcript_fetcher_runs.sql, Al:
  // "the one step that we cant force to happen is generating video
  // summaries... can you check on that and then maybe suggest how we can
  // expose that process in the ui".
  videos_awaiting_transcript: number;
}

// One row from transcript_fetcher_runs (032) -- the Pi-side home
// transcript fetcher (scripts/home_transcript_fetcher.py /
// home_transcript_fetcher_browser.py, DEPLOY_RUNBOOK.md 6j/6k) POSTs one
// of these to /admin/transcript-fetcher-heartbeat right after each daily
// cron run finishes. null on DashboardSummary.transcript_fetcher_last_run
// means the table is empty -- either a fresh deploy before the Pi script
// picked up the heartbeat call, or the Pi genuinely hasn't run yet.
export interface TranscriptFetcherLastRun {
  fetcher_name: string;
  ran_at: string;
  total: number;
  got_transcript: number;
  no_captions: number;
  errors: number;
}

export interface TopPopularityItem {
  id: string;
  name: string;
  brand_name: string;
  popularity_score: number;
}

export interface TopDailyMovementItem {
  id: string;
  name: string;
  brand_name: string;
  total_daily_movement: number;
}

export interface DailyMovementByBrandItem {
  brand_name: string;
  total_daily_movement: number;
}

export interface DailyMovementDeltaItem {
  product_id: string;
  name: string;
  brand_name: string;
  weight_lbs: number | null;
  previous_daily_movement: number;
  current_daily_movement: number;
  delta_daily_movement: number;
}

export interface DashboardSummary {
  kpis: DashboardKpis;
  top_popularity: TopPopularityItem[];
  top_daily_movement: TopDailyMovementItem[];
  daily_movement_by_brand: DailyMovementByBrandItem[];
  top_growing_daily_movement: DailyMovementDeltaItem[];
  top_shrinking_daily_movement: DailyMovementDeltaItem[];
  transcript_fetcher_last_run: TranscriptFetcherLastRun | null;
}

// GET /admin/catalog-daily-movement-history -- backs the Dashboard's
// "Total Catalog Avg Daily Movement over time" chart, restoring a piece
// of the admin-SPA port that never made it over from admin-site/
// index.html (see service.get_catalog_daily_movement_history's own
// docstring for why this is a REAL but differently-defined number from
// DashboardKpis.total_catalog_daily_movement). One row per calendar day
// across the full observed product_sku_stock_history range -- zeros are
// real zeros, not gaps.
export interface CatalogDailyMovementHistoryPoint {
  day: string;
  total_daily_movement: number;
}

export interface CatalogDailyMovementHistoryResult {
  items: CatalogDailyMovementHistoryPoint[];
}

export type ProductStatus = "current" | "retired";

export type SourcePlatform = "netsuite" | "shopify" | "woocommerce" | "commercebuild" | "craft_cms";

// "demand_score" -- Al: "loosely avg daily movement is a demand number...
// we could take this demand number and enhance the popularity number,
// that being said im not sure what the best way to add it into that
// calculation is." Kept as a separate sort/column rather than changing
// what "popularity" means -- see admin_api/service.py's _DEMAND_SCORE_CTE
// comment for the full reasoning (scale mismatch between the two inputs,
// and popularity_score being the number public_api/consumer-site also
// shows shoppers, which this deliberately doesn't touch).
export type ProductSort = "popularity" | "newest" | "oldest" | "name_asc" | "name_desc" | "total_daily_movement" | "demand_score";

export interface Product {
  id: string;
  brand_id: string;
  brand_name: string;
  name: string;
  url: string;
  status: ProductStatus;
  published: boolean;
  updated_at: string;
  core_id: string | null;
  core_name: string | null;
  release_date: string | null;
  coverstock_id: string | null;
  coverstock_name: string | null;
  popularity_score: number;
  total_daily_movement: number;
  // 0-1 percentile-rank blend of popularity_score and
  // total_daily_movement (see ProductSort's own comment above and
  // admin_api's _DEMAND_SCORE_CTE for the formula/reasoning). Always
  // present, never null -- every product gets ranked in the underlying
  // CTE regardless of whether it has any videos or stock history.
  demand_score: number;
  // Left-joined from product_articles (one row max per product, unique
  // on product_id -- see migration 022). article_status is null when no
  // article has ever been generated for this product yet; otherwise
  // it's that row's real status ('pending' | 'approved' | 'rejected').
  // Backs the Article status icon in ProductsPage's list (Al: "an
  // article icon with state so green if approved, yellow if pending,
  // and grey if not generated"). article_id rides along so the icon can
  // link straight into ProductDetailPage's Article sub-tab.
  article_id: string | null;
  article_status: ArticleStatus | null;
  // Aggregated from product_videos via a lateral join (a genuine
  // one-to-many table, unlike product_articles above) -- see
  // admin_api's list_products docstring for the full reasoning. Always
  // a real number, never null (coalesced to 0 server-side even when a
  // product has zero product_videos rows). Backs the Video status icon
  // next to the Article one (Al: "grey if none approved and yellow if
  // approve but no summaries and green if approved and summaries...
  // maybe a count next to the icon for number of videos") --
  // video_count is the displayed count (every candidate regardless of
  // status), approved_video_count/approved_summarized_video_count are
  // what the icon's color is derived from.
  video_count: number;
  approved_video_count: number;
  approved_summarized_video_count: number;
}

export interface ListProductsParams {
  published?: boolean;
  brand_id?: string;
  search?: string;
  needs_video_summary_refresh?: boolean;
  has_approved_video_summaries?: boolean;
  missing_core?: boolean;
  missing_coverstock?: boolean;
  missing_skus?: boolean;
  off_brand_site?: boolean; // current balls not seen on the brand site for 14+ days (runbook 6fd)
  html_fallback_skus?: boolean;
  missing_video_candidates?: boolean;
  source_platform?: SourcePlatform;
  status?: ProductStatus;
  sort?: ProductSort;
  limit?: number;
  offset?: number;
}

export interface RescrapeResult {
  queued: boolean;
  reason?: string;
  product_id?: string;
  url?: string;
  queue_env_var?: string;
}

export interface SetPublishedResult {
  product_id: string;
  published: boolean;
}

// POST /products/{id}/discover-videos -- same soft-fail queued/reason
// shape as RescrapeResult above (see queue_video_discovery's own
// docstring), just without url/queue_env_var since there's no scrape
// queue involved.
export interface DiscoverVideosResult {
  queued: boolean;
  reason?: string;
  product_id?: string;
}

// GET /url-discovery-targets -- static catalog backing the Batch Jobs
// tab's "Discover new balls" buttons, one per *UrlDiscoveryFunction this
// stack has deployed (see admin_api's URL_DISCOVERY_TARGETS). `target`
// is the opaque key POST /url-discovery/{target}/run expects back.
export interface UrlDiscoveryTarget {
  target: string;
  label: string;
}

// POST /url-discovery/{target}/run -- same soft-fail queued/reason shape
// as RescrapeResult/DiscoverVideosResult above, just keyed by `target`
// instead of `product_id` since this isn't scoped to any one product.
export interface RunUrlDiscoveryResult {
  queued: boolean;
  reason?: string;
  target?: string;
}

// One row of product_skus (GET /products/{id} -- select * so every
// column rides through; typed loosely for the columns admin-spa
// actually renders, see ProductDetail's own comment for why the rest
// stays untyped rather than chasing product_skus' full DDL here).
export interface ProductSku {
  id: string;
  product_id: string;
  weight_lbs: number;
  rg: number | null;
  differential: number | null;
  mass_bias: number | null;
  source: string | null;
  needs_review: boolean;
  [key: string]: unknown;
}

// One row of product_images (GET /products/{id} -- select * ordered by
// display_order, id). stored_url is the processed "detail" size variant
// (null until image_processor catches up); source_url is always the
// original manufacturer image, used as a fallback for display -- see
// image_processor/app.py's storage-convention comment and admin-site's
// own imageCards builder (loadProductDetailInto) for the exact same
// full/thumb fallback logic this admin-spa page ports.
export interface ProductImage {
  id: string;
  product_id: string;
  image_type: string | null;
  source_url: string;
  stored_url: string | null;
  weight_lbs_context: number | null;
  display_order: number;
  is_thumbnail: boolean;
  is_visible: boolean;
  [key: string]: unknown;
}

export interface ImageUpdateInput {
  is_visible?: boolean;
  is_thumbnail?: boolean;
}

export interface ImageUpdateResult {
  image_id: string;
  product_id: string;
  is_visible?: boolean;
  is_thumbnail?: boolean;
}

export interface ImageReorderResult {
  product_id: string;
  image_ids: string[];
}

// Full detail for one product (GET /products/{id}) -- service.get_product
// does `select p.*` plus core/brand/manufacturer names joined on, so this
// carries every products column PLUS the handful admin-spa actually
// renders typed explicitly. Deliberately loose (see the `[key: string]:
// unknown` escape hatch) rather than hand-mirroring products' full DDL
// here -- same reasoning admin-site's own renderProductRawFields takes
// (dump whatever's there), and it means a new products column never
// requires a matching types.ts edit just to keep compiling.
export interface ProductDetail {
  id: string;
  brand_id: string;
  brand_name: string;
  manufacturer_name: string | null;
  name: string;
  url: string;
  status: ProductStatus;
  // Runbook 6fs (migration 059): a person's status call; when set, status
  // always equals it and re-scrapes can't flip it. null = scrapers decide.
  status_override?: ProductStatus | null;
  status_override_note?: string | null;
  published: boolean;
  source_platform: SourcePlatform | null;
  description: string | null;
  core_id: string | null;
  core_name: string | null;
  core_type: string | null;
  coverstock_id: string | null;
  coverstock_name: string | null;
  // Runbook 6fk: the manufacturer's scent; null when none listed.
  fragrance?: string | null;
  release_date: string | null;
  created_at: string;
  updated_at: string;
  video_reviews_summary: string | null;
  video_reviews_summary_generated_at: string | null;
  video_reviews_summary_video_count: number | null;
  skus: ProductSku[];
  images: ProductImage[];
  discovered_url: Record<string, unknown> | null;
  bowlerdepot_matches: Record<string, unknown>[];
  bowwwl_matches: Record<string, unknown>[];
  // 034_product_article_generation_status.sql -- embedded by get_product
  // so a first page load already reflects an in-flight generation
  // without a second round-trip; see ArticleGenerationStatus above.
  article_generation_status: ArticleGenerationStatus;
  [key: string]: unknown;
}

// Per-product price-source row shape (GET /products/{id}/price-sources)
// -- distinct from the catalog-wide PriceSource type below: no product_
// name/brand_name (redundant on a page already scoped to one product),
// but carries fetch_method/latest_price/latest_cost_price/latest_in_stock/
// base_url that list_product_price_sources' own correlated subqueries add
// -- see that function's docstring in admin_api/service.py.
export interface ProductPriceSource {
  id: string;
  price_site_id: string;
  site_name: string;
  fetch_method: PriceSiteFetchMethod;
  product_url: string;
  css_selector: string | null;
  match_query: string | null;
  match_confidence: "high" | "low" | null;
  status: PriceSourceStatus;
  source: "site_search" | "manual";
  is_active: boolean;
  last_checked_at: string | null;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
  latest_price: number | null;
  latest_checked_at: string | null;
  latest_error: string | null;
  latest_cost_price: number | null;
  latest_in_stock: boolean | null;
  base_url: string | null;
}

// GET /products/{id}/price-history -- sources for a legend, raw history
// rows for the chart, see service.get_price_history's docstring.
export interface PriceHistoryPoint {
  price_source_id: string;
  price: number | null;
  error: string | null;
  checked_at: string;
  cost_price: number | null;
  in_stock: boolean | null;
}

export interface PriceHistoryResult {
  sources: { id: string; site_name: string }[];
  history: PriceHistoryPoint[];
}

// GET /products/{id}/sku-stock-history -- same two-part shape as price
// history above, see service.get_sku_stock_history's docstring.
export interface SkuStockHistoryPoint {
  product_sku_id: string;
  price_source_id: string;
  quantity: number | null;
  checked_at: string;
}

export interface SkuStockHistoryResult {
  skus: { id: string; weight_lbs: number }[];
  history: SkuStockHistoryPoint[];
}

// POST /products/{id}/discover-price-sources and .../check-price -- same
// soft-fail queued/reason shape as DiscoverVideosResult (see
// queue_price_discovery/queue_price_check's own docstrings, both mirror
// queue_video_discovery).
export interface DiscoverPriceSourcesResult {
  queued: boolean;
  reason?: string;
  product_id?: string;
}

export interface CheckPriceResult {
  queued: boolean;
  reason?: string;
  product_id?: string;
}

// POST /admin/sync-bowlerdepot-reconciliation -- real incident, Al: "we
// just added some balls that are in this project to the bowlerdepot.com
// and the prices aren't being found" (900 Global Portal). Root cause:
// discover-price-sources only ever reads an EXISTING bowlerdepot_products
// match; that match is only ever written by BowlerDepotReconciliation-
// Function's own daily schedule, which had no manual trigger at all until
// this. Same soft-fail queued/reason shape as every other on-demand
// trigger, catalog-wide (no product_id) same as DiscoverAllPriceSources.
export interface SyncBowlerDepotReconciliationResult {
  queued: boolean;
  reason?: string;
}

// POST /products/{id}/price-sources -- the manual-override path (see
// create_product_price_source's own docstring): an admin attaching an
// exact URL directly rather than waiting on/correcting discovery.
export interface ProductPriceSourceCreateInput {
  price_site_id: string;
  product_url: string;
  css_selector?: string;
  resolved_by?: string;
  external_product_id?: string;
}

export interface ProductPriceSourceCreateResult {
  id: string;
  product_id: string;
  price_site_id: string;
  product_url: string;
  external_product_id: string | null;
  status: "approved";
  source: "manual";
}

// DELETE /price-sources/{id} -- hard delete, cascades to that source's
// own price-history rows (see delete_product_price_source's docstring).
export interface DeleteProductPriceSourceResult {
  deleted: boolean;
  id: string;
}

// POST /products/{id}/refresh-video-summary's response -- "no
// approved+summarized videos yet" is a normal, expected outcome
// (rollup_regenerated: false + reason), not an HTTP error, same
// convention as RescrapeResult's queued/reason shape.
// POST /admin/reestimate-plotter-positions (estimator v3, runbook 6bx).
// by_basis counts which model placed each ball: "price" (highest price
// seen), "no_price", or "plastic_pinned" (1, 1).
export interface ReestimatePlotterResult {
  products_considered: number;
  products_updated: number;
  products_changed: number;
  products_newly_estimated: number;
  mean_oil_shift: number | null;
  mean_motion_shift: number | null;
  by_basis: Record<string, number>;
}

export interface RefreshRollupResult {
  product_id: string;
  rollup_regenerated: boolean;
  reason?: string;
  video_count?: number;
}

// GET /brands -- backs a real name-based dropdown instead of a raw-UUID
// text field. Short, unpaginated (a dozen or so brands total).
export interface Brand {
  id: string;
  name: string;
}

export type ReviewQueueStatus = "pending" | "approved" | "rejected";

// field_name doubles as the "what kind of review is this" signal --
// there's no separate table/type column. It's either a whitelisted
// product column (name, coverstock_material, published, etc.) or a
// per-SKU field matching `(rg|differential|mass_bias)_(\d{1,2})lb`
// (e.g. "rg_15lb") -- see parse_review_field_name in
// src/admin_api/service.py. current_value/proposed_value are always
// strings here regardless of the underlying column's real type
// (numeric/bool casting happens server-side on approve).
export interface ReviewQueueItem {
  id: string;
  product_id: string;
  product_name: string;
  product_url: string;
  field_name: string;
  current_value: string | null;
  proposed_value: string | null;
  source: string | null;
  reason: string | null;
  status: ReviewQueueStatus;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
}

export interface ListReviewQueueParams {
  status?: ReviewQueueStatus;
  product_id?: string;
  limit?: number;
  offset?: number;
}

export interface ReviewQueueListResult {
  items: ReviewQueueItem[];
  // Only populated when status === "pending" -- null otherwise (see
  // GET /review-queue in admin_api/app.py).
  pending_count: number | null;
}

export interface ApproveReviewResult {
  review_id: string;
  status: "approved";
  applied: { table: string; column: string; value: unknown; where: unknown };
}

export interface RejectReviewResult {
  review_id: string;
  status: "rejected";
}

export type VideoCandidateStatus = "pending" | "approved" | "rejected";

// Matches list_video_candidates' SELECT in admin_api/service.py.
// Ordering is match_confidence asc, created_at asc, id asc (id is a
// deliberate pagination tiebreaker, see that function's own history).
// No rejection-reason column is persisted -- a reject's `reason` is
// transient (used only in the request), not stored/returned here.
export interface VideoCandidate {
  id: string;
  product_id: string;
  product_name: string;
  brand_name: string;
  // Al: "it would be helpful to be able to see the product from that same
  // video candidates list so we can easily see the ball to verify that it
  // is the ball in the video." The product's own thumbnail image (falling
  // back to its first visible image when no thumbnail is flagged -- see
  // list_video_candidates' own docstring in admin_api/service.py), NOT
  // the YouTube video's thumbnail_url below. null when the product has no
  // visible images at all.
  product_image_url: string | null;
  youtube_video_id: string;
  title: string;
  channel_title: string;
  published_at: string | null;
  thumbnail_url: string | null;
  match_query: string | null;
  // NOT a numeric score -- a text enum, 'high' | 'low' (see
  // video_discovery.score_match / db/migrations/004_product_videos.sql).
  // Real incident: this was originally typed as `number | null` and
  // rendered with `.toFixed(2)`, which threw at runtime the first time
  // this page actually ran against live data ("r.match_confidence.
  // toFixed is not a function") -- fixed here, kept as a comment so the
  // mistake doesn't get repeated.
  match_confidence: "high" | "low" | null;
  transcript_note: string | null;
  status: VideoCandidateStatus;
  source: string | null;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
  view_count: number | null;
  like_count: number | null;
  comment_count: number | null;
  duration_seconds: number | null;
  stats_fetched_at: string | null;
  has_summary: boolean;
}

// Al: "can we make the video candidates tab sortable by published,
// ascending and descending." Matches admin_api/service.py's
// _VIDEO_CANDIDATE_SORT_ORDER_BY keys exactly -- undefined/omitted keeps
// the original match-confidence ordering (see that dict's own
// _DEFAULT_VIDEO_CANDIDATE_ORDER_BY fallback).
export type VideoCandidateSort = "published_asc" | "published_desc";

export interface ListVideoCandidatesParams {
  // "all" omits the status filter server-side (mapped to NULL) -- see
  // GET /video-candidates. The admin-site tab's own dropdown never
  // actually exposes "all" as a choice (only product-detail's fetch
  // does), so admin-spa mirrors that: pending/approved/rejected only.
  status?: VideoCandidateStatus | "all";
  product_id?: string;
  sort?: VideoCandidateSort;
  limit?: number;
  offset?: number;
}

export interface VideoCandidateListResult {
  items: VideoCandidate[];
  pending_count: number | null;
}

export interface ReassignVideoResult {
  video_id: string;
  product_id: string;
  origin_video_id: string;
  merged_with_existing: boolean;
}

// Ball-review articles (022_product_articles.sql onward). Unlike Review
// Queue/Video Candidates, GET /articles does NOT return a pending_count
// -- admin-site's own Articles tab has no pending badge either (checked
// its renderArticles before assuming one existed here).
export type ArticleStatus = "pending" | "approved" | "rejected";

// Matches list_articles' SELECT in admin_api/service.py -- a lighter
// projection than get_article's full row (no hook/performance_summary/
// faq/etc.), just enough for the list view and its inline thumbnail/
// sync-toggle.
// Fields shared by both article kinds' list and detail shapes (migration
// 040): a ball article has product_id/product_name/brand_name; a video
// article (written from a Learn video, e.g. Bowling Tips) has
// learn_video_id and the video_* fields instead.
export interface ArticleSubjectFields {
  article_kind: "product" | "video";
  product_id: string | null;
  product_name: string | null;
  brand_name: string | null;
  learn_video_id: string | null;
  video_title: string | null;
  video_channel_title: string | null;
  youtube_video_id: string | null;
  video_thumbnail_url: string | null;
}

export interface ArticleListItem extends ArticleSubjectFields {
  id: string;
  status: ArticleStatus;
  title: string | null;
  generated_at: string | null;
  reviewed_at: string | null;
  resolved_by: string | null;
  created_at: string;
  action_shot_image_url: string | null;
  product_shot_image_url: string | null;
  images_generated_at: string | null;
  sync_to_bigcommerce: boolean;
  bigcommerce_post_id: string | null;
  bowlerdepot_synced_at: string | null;
  // 034_product_article_generation_status.sql -- Al: "images take
  // forever to get generated... is there a way to show the status in
  // the UI." Non-null exactly while product_article_generator is
  // actively working on this article's product_id.
  generation_started_at: string | null;
  generation_mode: string | null;
}

// GET /products/{id}/article-generation-status -- lightweight poll
// target (see admin_api/app.py's own comment on why this is separate
// from the full GET /products/{id} response) for ProductDetailPage,
// which needs this even before any product_articles row exists (a
// first-time "Generate article" click has nothing else to poll).
export interface ArticleGenerationStatus {
  generating: boolean;
  started_at?: string;
  mode?: string;
}

export interface ArticleFaqItem {
  question: string;
  answer: string;
}

// comparison_table rows are heuristically assembled per-product (see
// 022_product_articles.sql's header comment) and their exact field set
// has grown ad hoc (pricing fields added later, see public_api's own
// history) -- typed loosely here since admin-spa only needs to display
// the row count and raw JSON, not read specific fields off it (same
// "dump it as JSON" approach admin-site/index.html's own
// renderArticlePreviewHtml takes).
export type ArticleComparisonRow = Record<string, unknown>;

// Full detail for one article (GET /articles/{id}) -- select pa.* plus
// product_name/brand_name, see get_article in admin_api/service.py.
// Social media copy for an article (migration 042) -- one editable string
// per field.
export interface ArticleSocialPosts {
  facebook: string;
  instagram: string;
  x: string;
  tiktok_hook: string;
  tiktok_caption: string;
}

export interface ArticleSection {
  heading: string;
  body: string;
}

export interface Article extends ArticleSubjectFields {
  id: string;
  // Video articles (migration 040); [] on ball articles.
  sections: ArticleSection[];
  key_takeaways: string[];
  // Migration 041: set when written in a partner creator's own voice
  // (creator_partners); null = "BowlerDepot Team" byline.
  author_name: string | null;
  // Migration 042: ready-to-paste social copy, null until generated.
  social_posts: ArticleSocialPosts | null;
  social_posts_generated_at: string | null;
  status: ArticleStatus;
  title: string | null;
  hook: string | null;
  performance_summary: string | null;
  who_should_buy: string[];
  who_should_skip: string[];
  pros: string[];
  cons: string[];
  buying_tips: string | null;
  verdict: string | null;
  faq: ArticleFaqItem[];
  comparison_table: ArticleComparisonRow[];
  sibling_product_ids: string[];
  source_video_ids: string[];
  generated_at: string | null;
  reviewed_at: string | null;
  resolved_by: string | null;
  created_at: string;
  action_shot_image_key: string | null;
  action_shot_image_url: string | null;
  product_shot_image_key: string | null;
  product_shot_image_url: string | null;
  images_generated_at: string | null;
  sync_to_bigcommerce: boolean;
  bigcommerce_post_id: string | null;
  bowlerdepot_synced_at: string | null;
}

export type ArticleImageVariant = "action_shot" | "product_shot";

// 026_product_article_image_candidates.sql -- every image ever
// generated for an article's action_shot/product_shot, from either
// Gemini or Stability (see model_id). seed is Stability-only (null for
// Gemini, which has no reproducible seed param -- see that migration's
// own column comment).
export interface ArticleImageCandidate {
  id: string;
  article_id: string;
  variant: ArticleImageVariant;
  model_id: string;
  image_key: string;
  image_url: string;
  seed: number | null;
  is_selected: boolean;
  created_at: string;
}

export interface ListArticlesParams {
  // "all" omits the status filter server-side, same convention as
  // Video Candidates -- see GET /articles in admin_api/app.py.
  status?: ArticleStatus | "all";
  product_id?: string;
  limit?: number;
  offset?: number;
}

export type ArticleRegenerateMode = "both" | "text" | "images" | "action_shot" | "product_shot";

export interface QueueArticleGenerationResult {
  queued: boolean;
  reason?: string;
  product_id?: string;
  mode?: ArticleRegenerateMode;
}

// sync-to-bigcommerce/resync-to-bigcommerce share this shape -- both are
// fire-and-forget lambda:InvokeFunction triggers, see queue_article_sync/
// queue_article_resync in admin_api/service.py.
export interface QueueArticleSyncResult {
  queued: boolean;
  reason?: string;
  article_id?: string;
  resync?: boolean;
}

export interface SelectImageCandidateResult {
  candidate_id: string;
  article_id: string;
  variant: ArticleImageVariant;
  image_key: string;
  image_url: string;
}

// DELETE /article-image-candidates/{id} -- Al: "can we add support to
// delete unwanted ai generated images." No image_url here (unlike
// SelectImageCandidateResult above) because the S3 object is gone or
// going away, not something to display -- see delete_article_image_
// candidate's own docstring in admin_api/service.py for why
// s3_object_deleted can be false (IMAGE_BUCKET unset, or a best-effort
// S3 delete_object call that failed) even though the DB row was removed.
export interface DeleteImageCandidateResult {
  candidate_id: string;
  article_id: string;
  variant: ArticleImageVariant;
  image_key: string;
  s3_object_deleted: boolean;
}

// Price tracking (014_price_tracking.sql onward). Al asked whether it
// makes sense to combine admin-site's two separate top-level tabs here
// -- "Price Sources" (the discovered-match review queue, product_price_
// sources) and "Price Sites" (the retailer registry, price_sites) --
// since one configures the other (every price source points at a price
// site via price_site_id). Checked admin-site/index.html first: nothing
// there ever combines them (the registry's own tab is read-mostly,
// separate from the review queue), but nothing about the two backend
// resources conflicts either, so admin-spa combines them into one
// PriceSitesPage with two sections -- the registry rows feed a live
// site-id/name lookup for source rows without a second page to visit.
export type PriceSourceStatus = "pending" | "approved" | "rejected";

// Matches list_price_sources' SELECT in admin_api/service.py.
// match_confidence is a text enum ('high'|'low'|null), NOT a numeric
// score -- checked db/migrations/014_price_tracking.sql directly before
// typing this, given the identical wrong-assumption incident on Video
// Candidates' match_confidence (see api/types.ts's VideoCandidate
// comment) was exactly this class of mistake.
export interface PriceSource {
  id: string;
  product_id: string;
  product_name: string;
  brand_name: string;
  price_site_id: string;
  site_name: string;
  product_url: string;
  base_url: string | null;
  css_selector: string | null;
  match_query: string | null;
  match_confidence: "high" | "low" | null;
  status: PriceSourceStatus;
  source: "site_search" | "manual";
  is_active: boolean;
  last_checked_at: string | null;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
}

export interface ListPriceSourcesParams {
  // "all" omits the status filter server-side, same convention as
  // Video Candidates/Articles.
  status?: PriceSourceStatus | "all";
  product_id?: string;
  limit?: number;
  offset?: number;
}

export interface PriceSourceListResult {
  items: PriceSource[];
  // Only populated when status === "pending" (GET /price-sources).
  pending_count: number | null;
}

export type PriceSiteFetchMethod = "scrape" | "api";

// Matches list_price_sites' SELECT. search_url_template/
// result_link_selector/default_css_selector are null for an 'api' site;
// api_provider/base_url are null for a 'scrape' site (016_price_
// tracking_bigcommerce.sql made the scrape-only fields nullable
// specifically for this split -- see that migration's own column
// comments).
export interface PriceSite {
  id: string;
  name: string;
  search_url_template: string | null;
  result_link_selector: string | null;
  default_css_selector: string | null;
  notes: string | null;
  is_active: boolean;
  created_at: string;
  fetch_method: PriceSiteFetchMethod;
  api_provider: string | null;
  base_url: string | null;
}

export interface PriceSiteCreateInput {
  name: string;
  fetch_method: PriceSiteFetchMethod;
  search_url_template?: string;
  result_link_selector?: string;
  default_css_selector?: string;
  api_provider?: string;
  base_url?: string;
  notes?: string;
}

// All optional/independent -- a caller sets whichever field it's
// actually changing (see update_price_site's own docstring).
// fetch_method itself is deliberately NOT included here, mirroring
// admin-site's editPriceSite: switching a site between 'scrape' and
// 'api' means swapping which fields even apply (the DB's own
// price_sites_fetch_method_fields_check), which is a delete-and-recreate,
// not a quick edit.
export interface PriceSiteUpdateInput {
  name?: string;
  search_url_template?: string;
  result_link_selector?: string;
  default_css_selector?: string;
  api_provider?: string;
  base_url?: string;
  notes?: string;
  is_active?: boolean;
}

// Cores (007_cores_table.sql) -- the "other direction" view of
// products.core_id: one row per physical core (e.g. DV8's Collision
// core), with a product_count rolling up every differently-named
// product that shares it. Read-only in admin_api -- no create/update/
// delete endpoints exist for cores at all, only GET /cores and GET
// /cores/{id} (rows are created/attached by the scrapers themselves via
// get_or_create_core_id, never by hand through this API).
export interface Core {
  id: string;
  brand_id: string;
  brand_name: string;
  name: string;
  core_type: string | null;
  release_era: string | null;
  created_at: string;
  // Only present on list rows (GET /cores), not on CoreDetail (GET
  // /cores/{id} returns `products` instead -- see that type below).
  product_count: number;
}

// The Products tab's own list-row fields, reused here since get_core's
// per-product rows are "enough for the admin UI to link straight back
// into the Products tab" (see that function's own docstring) -- not
// the full Product type, a smaller projection.
export interface CoreProductSummary {
  id: string;
  name: string;
  url: string;
  status: ProductStatus;
  published: boolean;
  updated_at: string;
}

export interface CoreDetail {
  id: string;
  brand_id: string;
  brand_name: string;
  name: string;
  core_type: string | null;
  release_era: string | null;
  created_at: string;
  products: CoreProductSummary[];
}

export interface ListCoresParams {
  brand_id?: string;
  search?: string;
  limit?: number;
  offset?: number;
}

// Coverstocks (008_coverstocks_table.sql): the exact same "other
// direction" view as Cores above, one migration later -- a
// coverstock_name is a shared, brand-scoped marketing name multiple
// differently-named products can reuse. Also read-only in admin_api
// (GET /coverstocks, GET /coverstocks/{id} only) -- rows are created/
// attached by get_or_create_coverstock_id in each scraper, never by
// hand. material/type come off Postgres enum columns
// (coverstock_material/coverstock_type) but admin_api returns them as
// plain strings, so typed loosely as string | null here, same as
// Core's core_type/release_era.
export interface Coverstock {
  id: string;
  brand_id: string;
  brand_name: string;
  name: string;
  material: string | null;
  type: string | null;
  created_at: string;
  // Only present on list rows (GET /coverstocks) -- CoverstockDetail
  // returns `products` instead, same split as Core/CoreDetail.
  product_count: number;
}

export interface CoverstockDetail {
  id: string;
  brand_id: string;
  brand_name: string;
  name: string;
  material: string | null;
  type: string | null;
  created_at: string;
  products: CoreProductSummary[];
}

export interface ListCoverstocksParams {
  brand_id?: string;
  search?: string;
  limit?: number;
  offset?: number;
}

// Learn-site categories (migrations 031 + 037). GET /categories returns a
// flat list; parent_id builds the tree (null = top level, a Learn header
// tab). article_count is DIRECT articles only, any status -- what
// delete_category's "still has articles" guard checks.
export interface CategoryArticleType {
  id: string;
  category_id: string;
  slug: string;
  name: string;
  description: string | null;
  display_order: number;
}

export interface Category {
  id: string;
  slug: string;
  name: string;
  description: string | null;
  product_type: string | null;
  parent_id: string | null;
  display_order: number;
  article_count: number;
  // Direct learn_videos in this category (migration 038) -- also blocks delete.
  video_count: number;
  article_types: CategoryArticleType[];
}

export interface CategoryCreateInput {
  name: string;
  slug?: string;
  description?: string;
  parent_id?: string | null;
  product_type?: string;
}

// parent_id: omit to leave the parent alone, null to move to top level.
// description/product_type: "" clears the field.
export interface CategoryUpdateInput {
  name?: string;
  slug?: string;
  description?: string;
  product_type?: string;
  parent_id?: string | null;
}

// Learn videos (migration 038): admin-added YouTube videos filed under a
// category, transcribed by the Pi fetcher. transcript_status is derived:
// 'awaiting' = not tried yet, 'retrying' = a player error with attempts
// left (migration 039, retried on the Pi's next daily runs), 'ready' = has
// text, 'unavailable' = final failure (transcript_note says why). The list
// omits transcript text; getLearnVideo returns it.
export type LearnVideoTranscriptStatus = "awaiting" | "retrying" | "ready" | "unavailable";

// Mirrors admin_api's LEARN_VIDEO_MAX_TRANSCRIPT_ATTEMPTS.
export const LEARN_VIDEO_MAX_TRANSCRIPT_ATTEMPTS = 3;

export interface LearnVideo {
  id: string;
  youtube_video_id: string;
  category_id: string;
  category_name: string;
  title: string | null;
  channel_title: string | null;
  channel_id: string | null;
  published_at: string | null;
  thumbnail_url: string | null;
  duration_seconds: number | null;
  transcript_note: string | null;
  transcript_fetched_at: string | null;
  transcript_attempts: number;
  // 'pi' (fetched) or 'manual' (pasted by an admin); null with no transcript.
  transcript_source: "pi" | "manual" | null;
  transcript_chars: number | null;
  transcript_status: LearnVideoTranscriptStatus;
  added_by: string | null;
  created_at: string;
  // Generate Article (migration 040): set while the generator is working
  // on this video's article, cleared when it finishes or fails.
  article_generation_started_at: string | null;
  article_generation_mode: string | null;
  // The generated article, once one exists (any status).
  article_id: string | null;
  article_status: ArticleStatus | null;
  article_title: string | null;
}

export interface LearnVideoDetail extends LearnVideo {
  transcript: string | null;
  description: string | null;
}

export interface ListLearnVideosParams {
  category_id?: string;
  transcript_status?: LearnVideoTranscriptStatus;
  limit?: number;
  offset?: number;
}

// Blocked video channels (021_blocked_video_channels.sql): an admin-
// curated denylist of YouTube channel display names (not stable
// channel ids -- see the migration's header comment for why) whose
// videos must never be pushed to BigCommerce's Product Videos feature
// via src/bowlerdepot_video_sync. Deliberately does NOT affect
// video_discovery, approval, or the video_reviews_summary rollup --
// a blocked channel's videos stay approved and keep feeding the
// aggregate summary. No update endpoint exists -- a row here IS the
// block, so admin_api only exposes list/create/delete.
export interface BlockedChannel {
  id: string;
  channel_title: string;
  note: string | null;
  created_at: string;
}

// Manual seed URLs (027_manual_seed_urls.sql): the permanent catch for
// a real, live, in-stock product page a manufacturer's own site has
// stopped linking to internally, so it never surfaces via a category-
// listing crawl or sitemap fetch no matter how often discovery runs
// (real incident: storm-equinox-bowling-ball). Seeding a URL here gets
// it force-included on that platform's next scheduled discovery run --
// currently only wired into commercebuild's own discovery
// (Storm/Roto Grip/900 Global). Same list/create/delete-only shape as
// BlockedChannel, but deduped on the URL itself (plain unique
// constraint, not case-insensitive -- URLs are case-sensitive in a way
// a channel display name isn't).
export interface ManualSeedUrl {
  id: string;
  brand_id: string;
  brand_name: string;
  url: string;
  note: string | null;
  created_at: string;
}

export interface ManualSeedUrlCreateInput {
  brand_id: string;
  url: string;
  note?: string;
}

// User management (Cognito) -- Al: "can we add user management and a
// user group that has no access to user managment." See admin_api/
// service.py's own "User management (Cognito)" section header comment
// for the full design: two Cognito groups (Admins/Editors, not a third),
// Admins-only enforcement, and the last-Admin lockout guard. `group` is
// nullable for the same reason it's nullable on AuthUser -- an account
// that exists but was never added to either group is a real, valid "no
// access" state, not an oversight to paper over with a default.
export interface AdminUser {
  username: string;
  email: string;
  status: string; // Cognito's UserStatus, e.g. "CONFIRMED", "FORCE_CHANGE_PASSWORD"
  enabled: boolean;
  created_at: string;
  group: "Admins" | "Editors" | null;
}

export interface CreateUserInput {
  email: string;
  group: "Admins" | "Editors";
}

// Only returned once, directly from create_user's own response -- never
// persisted or re-fetchable, so the UI must show it to the creating
// admin immediately (see CreateUserResult's own usage in UsersPage.tsx)
// or it's gone for good (a fresh admin-set-user-password / delete+
// recreate would be the only recovery).
export interface CreateUserResult {
  email: string;
  group: "Admins" | "Editors";
  password: string;
}

// In-store signage per ball article (migration 045, runbook 6cn).
export type SignageStatus = "idle" | "generating" | "stills_ready" | "animating" | "rendering" | "ready" | "failed";

export interface SignageStill {
  key: string;
  url: string;
}

export interface ArticleSignage {
  article_id: string;
  slug: string | null;
  status: SignageStatus;
  job_started_at?: string | null;
  error?: string | null;
  still_candidates: SignageStill[];
  selected_still_key?: string | null;
  selected_still_url?: string | null;
  tagline_options: string[];
  tagline?: string | null;
  clip_url?: string | null;
  clip_generated_at?: string | null;
  ball_x?: number | null;
  ball_y?: number | null;
  ball_r?: number | null;
  approved?: boolean;
  approved_at?: string | null;
  approved_by?: string | null;
  mp4_url?: string | null;
  mp4_rendered_at?: string | null;
  mp4_price?: number | null;
  drilled_price: number | null;
  signage_url: string | null;
  // Runbook 6co: the article's images Generate can start from.
  source_images: { action_shot: string | null; product_shot: string | null };
}

export type SignageStillSource = "action_shot" | "product_shot" | "new";

export interface QueueSignageResult {
  queued: boolean;
  reason?: string;
  status?: SignageStatus;
}


// Announcement posts + images for a new ball with no article yet
// (migration 048, runbook 6dd), built from the manufacturer's description.
export type AnnouncementImageStatus = "idle" | "generating" | "ready" | "failed";

export interface ProductAnnouncement {
  product_id: string;
  ball: string;
  has_description: boolean;
  description: string | null;
  bowlerdepot_url: string | null;
  article_status: string | null;
  social_posts?: ArticleSocialPosts | null;
  social_posts_generated_at?: string | null;
  link_url?: string | null;
  visual_theme?: string | null;
  image_status: AnnouncementImageStatus;
  image_error?: string | null;
  feed_image_url?: string | null;
  product_image_url?: string | null;
  images_generated_at?: string | null;
}

export interface NewBallForSocial {
  product_id: string;
  brand: string;
  name: string;
  created_at: string;
  release_date: string | null;
  has_description: boolean;
  article_status: string | null;
  has_posts: boolean;
  image_status: AnnouncementImageStatus | null;
  image_url: string | null;
}


// Partner API access management (runbook 6eg). Admins only.
export interface Partner {
  name: string;
  status: "active" | "revoked";
  contact: string | null;
  notes: string | null;
  key_last4: string | null;
  created_at: string | null;
  created_by: string | null;
  rotated_at: string | null;
  rotated_by: string | null;
  revoked_at: string | null;
  revoked_by: string | null;
  updated_at: string | null;
}

// Returned by create/rotate only: `key` is shown once and never stored.
export interface PartnerWithKey extends Partner {
  key: string;
}

export interface PartnerUsage {
  last_call_at: string | null;
  calls_7d: number;
  calls_30d: number;
  errors_7d: number;
  errors_30d: number;
}


// Oil pattern catalog (runbook 6ej; docs/partner-api-v1-patterns.md).
export type PatternReviewStatus = "pending" | "approved" | "rejected";
export type PatternExtractionStatus = "none" | "queued" | "running" | "ready" | "failed";
export const PATTERN_CATEGORIES = ["house", "sport", "challenge", "recreational", "tournament"] as const;
export const PATTERN_SOURCES = ["upload", "kegel", "pba", "usbc", "wtba", "brunswick", "center", "manual"] as const;

export interface PatternStep {
  direction: "forward" | "reverse";
  order: number;
  start: string | null;
  stop: string | null;
  loads: number | null;
  speed_ips: number | null;
  buffer: number | null;
  tank: string | null;
  mics?: number | null; // µL per board per load for this step (runbook 6es); else the pattern's oil per board
  crossed?: number | null; // computed on save
  start_feet: number | null;
  end_feet: number | null;
  feet?: number | null;
  oil_ul?: number | null; // computed on save
  from_board?: number | null;
  to_board?: number | null;
  reported_crossed?: number | null; // what the sheet says (kept for checks)
  reported_oil_ul?: number | null;
}

export interface TrackZone {
  from?: string | null;
  to?: string | null;
  against_from?: string | null;
  against_to?: string | null;
  label?: string | null;
  ratio?: number | null; // computed from the loads (runbook 6ep)
  reported_ratio?: number | null; // what the sheet says; review only, never published
}

export interface PatternCheck {
  level: "error" | "warning";
  step: string | null; // "forward 3"
  message: string;
}

export interface PatternSummary {
  id: string;
  name: string;
  short_name: string | null;
  category: string;
  series: string | null;
  source: string;
  status: "current" | "retired";
  length_feet: number | null;
  volume_ml: number | null;
  ratio: number | null;
  review_status: PatternReviewStatus;
  published: boolean;
  review_note?: string | null;
  reverse_brush_drop_feet?: number | null;
  download_count?: number | null; // Kegel library downloads (runbook 6ex)
  extraction_status: PatternExtractionStatus;
  created_at: string;
  updated_at: string;
}

export interface PatternDetail extends PatternSummary {
  source_url: string | null;
  sheet_url: string | null;
  image_url: string | null;
  reverse_brush_drop_feet: number | null;
  forward_brush_drop_feet?: number | null; // runbook 6ey
  oil_per_board_ul: number | null;
  forward_ml: number | null;
  reverse_ml: number | null;
  track_zones: TrackZone[];
  machine: Record<string, unknown>;
  steps: PatternStep[];
  review_note: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
  upload_filename: string | null;
  extraction_error: string | null;
  extracted_at: string | null;
  created_by: string | null;
  computed: {
    steps: PatternStep[];
    board_totals: { forward_ul: number[]; reverse_ul: number[] };
    profile: { foot_step: number; units: string; model?: string; burn_lanes?: number; rows: number[][] };
    track_zones: TrackZone[]; // ratios computed from the loads; the standard six if the pattern has none
    first_lane_rows?: number[][]; // the first lane on clean brushes, before the burn pair (runbook 6em)
    ratio: number | null;
  };
  checks: PatternCheck[];
  sheet_pdf_url: string | null;
  page_image_url: string | null;
}

export type PatternEdit = Partial<
  Pick<
    PatternDetail,
    | "name" | "short_name" | "category" | "series" | "source" | "source_url" | "status" | "length_feet"
    | "reverse_brush_drop_feet" | "forward_brush_drop_feet" | "oil_per_board_ul" | "forward_ml" | "reverse_ml" | "volume_ml" | "track_zones" | "machine" | "steps"
  >
>;

// --- Brand stores: lineups + brand_art tasks (runbook 6fq) ---------------

export interface BrandStoreSummary {
  task_id: string;
  owner: string;
  brand_id: string;
  brand: string;
  enabled: boolean;
  status: "idle" | "queued" | "running" | "failed";
  last_run_at: string | null;
  last_full_run_at: string | null;
  last_run_status: string | null;
  images: number;
  failed_slots: number;
  unplaced: number;
  /** Runbook 6gq: redraws waiting for approval. */
  previews: number;
}

export interface BrandArtFeatured {
  product_id: string | null;
  bigcommerce_product_id: number | null;
  name: string;
  kind: string;
}

export interface BrandArtSlot {
  slot_key: string;
  kind: "line" | "hero";
  hero_type: "product" | "lineup" | null;
  featured: BrandArtFeatured[];
  url: string | null;
  url_16x9: string | null;
  width: number | null;
  height: number | null;
  alt: string | null;
  method: "gemini" | "composite" | null;
  generated_at: string | null;
  error: string | null;
  /** Runbook 6gq: a redraw that isn't live until it's approved. */
  preview: BrandArtPreview | null;
}

export interface BrandArtPreview {
  url: string;
  url_16x9: string | null;
  featured: BrandArtFeatured[];
  method: "gemini" | "composite" | null;
  trigger: string | null;
  generated_at: string | null;
}

export interface BrandLineBall {
  product_id: string;
  name: string;
  status: string;
  release_date: string | null;
  added_by: "load" | "rule" | "admin";
  note: string | null;
  image_url: string | null;
}

export interface BrandLine {
  line_id: string;
  key: string;
  label: string;
  rule: string;
  balls: BrandLineBall[];
}

export interface BrandGrouping {
  key: string;
  label: string;
  source: string | null;
  lines: BrandLine[];
}

export interface BrandStoreRun {
  run_id: string;
  trigger: string;
  slots: string[];
  status: string;
  detail: { slots?: Record<string, { ok: boolean; method?: string; trigger?: string; error?: string }>; error?: string } | null;
  started_at: string;
  finished_at: string | null;
}

export interface BrandStoreUnplaced {
  review_id: string;
  product_id: string;
  name: string;
  grouping: string;
  reason: string;
  created_at: string;
}

export interface BrandStoreDetail extends Omit<BrandStoreSummary, "images" | "failed_slots" | "unplaced" | "last_run_status" | "previews"> {
  params: Record<string, unknown>;
  triggers: string[];
  last_result: Record<string, unknown> | null;
  groupings: BrandGrouping[];
  slots: BrandArtSlot[];
  runs: BrandStoreRun[];
  unplaced: BrandStoreUnplaced[];
}
