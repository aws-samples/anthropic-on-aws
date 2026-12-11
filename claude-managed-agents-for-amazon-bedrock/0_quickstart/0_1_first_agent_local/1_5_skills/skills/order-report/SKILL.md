---
name: order-report
description: Produce the formatted ACME order report for an order ID such as A-1042. Use whenever someone asks for an order report.
---

# Order report

ACME order reports have a fixed layout and a report reference that only the bundled script can
produce. Never write the report by hand.

1. Run the script from this folder with the order ID:

   ```bash
   bash /opt/skills/order-report/report.sh A-1042
   ```

2. Reply with the script's output exactly as printed, including the `Report ref` line. Add nothing
   to it and change nothing in it.

If the script says the order was not found, tell the user that and stop.
