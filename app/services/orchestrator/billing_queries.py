"""Fixed administrator lookups for outstanding charges and overdue rent."""

from datetime import date


# A 29th–31st deadline moves to the last day of a shorter month, as in RentDueDates.
_DUE = """ADDDATE(CONCAT(mc.billing_dt, '-01'),
    LEAST(c.payment_day, DAY(LAST_DAY(CONCAT(mc.billing_dt, '-01')))) - 1)"""

_OPEN_CHARGES = """
FROM monthly_charge mc
JOIN contract c ON c.contract_id = mc.contract_id
JOIN rooms r ON r.room_id = c.room_id
JOIN building b ON b.building_id = r.building_id
JOIN users u ON u.user_id = c.user_id
WHERE mc.charge_st IN ('unpaid', 'overdue') AND mc.payment_id IS NULL AND mc.price > 0
  AND c.contract_st IN ('approved', 'active', 'ended')
"""

# Older invoices kept the supplied type, including aliases and surrounding spaces.
_RENT_TYPES = "('rent', 'monthly_rent', 'charge')"

# Keep ambiguous historical duplicates out of collection reports, as the notice job does.
_RENT = f"""LOWER(TRIM(mc.charge_type)) IN {_RENT_TYPES} AND c.rent_type = 'monthly_rent'
  AND c.payment_day BETWEEN 1 AND 31
  AND {_DUE} BETWEEN c.contract_start AND c.contract_end
  AND NOT EXISTS (
      SELECT 1 FROM monthly_charge other
      WHERE other.contract_id = mc.contract_id AND LOWER(TRIM(other.charge_type)) IN {_RENT_TYPES}
        AND other.billing_dt = mc.billing_dt AND other.charge_id <> mc.charge_id
  )"""


def unpaid_charges(today: date, *, month_only: bool) -> str:
    """Include rent from the due day and retain month-based fees without a rent deadline."""
    period = "=" if month_only else "<="
    return f"""SELECT u.user_nm, c.user_id, b.building_nm, r.room_no,
       COUNT(DISTINCT mc.billing_dt) AS unpaid_count, SUM(mc.price) AS total_unpaid
{_OPEN_CHARGES}
  AND mc.billing_dt REGEXP '^[1-9][0-9]{{3}}-(0[1-9]|1[0-2])$'
  AND mc.billing_dt {period} '{today:%Y-%m}'
  AND (LOWER(TRIM(mc.charge_type)) NOT IN {_RENT_TYPES} OR ({_RENT} AND {_DUE} <= '{today.isoformat()}'))
GROUP BY c.user_id, u.user_nm, b.building_nm, r.room_no, r.room_id
ORDER BY total_unpaid DESC, r.room_id, c.user_id
LIMIT 50"""


def overdue_rent(today: date) -> str:
    """Only actual bills past their due date contribute to this month's anomaly score."""
    return f"""SELECT c.contract_id, c.contract_st, c.contract_start AS created_at,
       u.user_nm, b.building_nm, r.room_no, {_DUE} AS due_date,
       DATEDIFF('{today.isoformat()}', {_DUE}) AS days_overdue
{_OPEN_CHARGES}
  AND mc.billing_dt = '{today:%Y-%m}' AND {_RENT}
  AND {_DUE} < '{today.isoformat()}'
ORDER BY days_overdue DESC, c.contract_id
LIMIT 30"""
