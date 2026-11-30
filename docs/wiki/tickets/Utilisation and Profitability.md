# Utilisation and profitability

**Utilisation** (`/admin/utilisation`, super admins) reviews a month of ticket time.

* **Technicians**: hours logged, billable and non-billable, utilisation (all logged time over
  capacity) and billable utilisation (billable time over capacity). Capacity is the month's
  weekdays (up to today for the current month) times **Hours a technician works a day**, 8 by
  default. 70% billable utilisation or more shows green, 35% to 70% amber, below 35% red.
* **Companies**: hours worked, this month's share of **service agreement** fees (a monthly fee each
  month, a quarterly fee a third, a yearly fee a twelfth, a prepaid block's fee spread over the
  block's months), billable time at its labour type's rate, revenue and the **effective hourly
  rate** (revenue over every hour worked). Enter an **Internal cost per hour** to see cost and
  margin; the least profitable companies are listed first.

The figures are estimates for reviewing contracts and workloads; agreements never change invoicing.
**Download CSV** exports the report; `GET /api/utilisation?month=YYYY-MM` returns it as JSON.
