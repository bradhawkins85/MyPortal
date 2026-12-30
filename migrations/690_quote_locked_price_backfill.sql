-- phase: backfill
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Lock existing quote lines at today's shop price. Subscription products choose
-- between several prices in code, so their lines are left for MyPortal to lock
-- when the quote's link is next opened.
UPDATE shop_quotes
SET unit_price = (
  SELECT CASE WHEN c.is_vip = 1 AND p.vip_price IS NOT NULL THEN p.vip_price ELSE p.price END
  FROM shop_products AS p, companies AS c
  WHERE p.id = shop_quotes.product_id
    AND c.id = shop_quotes.company_id
    AND p.subscription_category_id IS NULL
)
WHERE unit_price IS NULL;
