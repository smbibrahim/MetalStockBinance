"""Patch an existing FalconBull v1.26 Pine strategy to emit Cornix /close for ALL exits.
Usage: python apply_cornix_patch.py FalconBull_V1.26_Four_Market_Research.pine
The output file is beside the input; trade profile and order logic remain unchanged.
"""
from pathlib import Path
import sys

if len(sys.argv)!=2:
    raise SystemExit("Usage: python apply_cornix_patch.py <existing-v1.26.pine>")
src=Path(sys.argv[1])
data=src.read_text(encoding="utf-8-sig")
required=[
    'string cornixSymbol = str.lower(str.replace_all(tickerUpper, ".P", ""))',
    'alert_message = "", alert_loss = bracketExitAlertMessage',
    'bracketExitAlertMessage(bool isLong, bool isProfit) =>',
    'enableExitAlertsInput ? "EXIT REASON: "',
]
for token in required:
    if token not in data:
        raise SystemExit("Source differs from expected V1.26 pattern: "+token)
data=data.replace("//@version=6\n","//@version=6\n// v1.8.27 All-exit Cornix alert integration.\n",1)
data=data.replace(
    'string cornixSymbol = str.lower(str.replace_all(tickerUpper, ".P", ""))',
    'string cornixSymbol = "#" + str.upper(str.replace_all(tickerUpper, ".P", ""))')
data=data.replace(
    'bracketExitAlertMessage(bool isLong, bool isProfit) =>\n'
    '    enableExitAlertsInput ? "EXIT REASON: " + (isProfit ? "take-profit" : "stop-loss") +\n'
    '         " | SYMBOL: " + syminfo.ticker + " | STRATEGY: " + autoStrategyLabel : ""',
    'bracketExitAlertMessage(bool isLong, bool isProfit) =>\n'
    '    enableExitAlertsInput and enableCornixCloseInput ? dynamicCornixCloseCommand : ""')
data=data.replace('alert_message = "", alert_loss = bracketExitAlertMessage',
                  'alert_message = dynamicCornixCloseCommand, alert_loss = bracketExitAlertMessage')
data=data.replace('numStr(math.abs(qty), "0.########")','numStr(math.abs(qty), "0.################")')
out=src.with_name("FalconBull_V1.27_All_Exits_Cornix.pine")
out.write_text(data,encoding="utf-8")
print("Created",out)
