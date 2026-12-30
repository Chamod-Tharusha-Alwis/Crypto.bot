//+------------------------------------------------------------------+
//|                                                 DemoBridgeEA.mq5 |
//|     DEMO-ONLY Local MQL5 Bridge for XAUUSD History & Execution   |
//|  NEVER ALLOWS REAL-MONEY ACCOUNTS (ACCOUNT_TRADE_MODE_DEMO ONLY) |
//+------------------------------------------------------------------+
#property copyright "Algo Trading Platform (DEMO ONLY)"
#property version   "1.30"
#property strict

#include <Trade\Trade.mqh>

input string InpBackendBaseUrl   = "https://trade.chamodtharusha.com.lk"; // Configurable HTTPS domain (or http://127.0.0.1:8000 for local dev) — whitelist in MT5 Options->Expert Advisors
input string InpBridgeToken      = "";                      // Match MT5_EA_BRIDGE_TOKEN in Render/.env (never commit)
input string InpSymbol           = "XAUUSD";                // Gold symbol on demo broker
input ENUM_TIMEFRAMES InpTF      = PERIOD_H1;               // Primary timeframe
input int    InpHistoryBars      = 500;                     // Closed bars to sync on startup
input int    InpPollIntervalSec  = 5;                       // Timer poll interval (seconds)
input int    InpBrokerUtcOffsetH = 0;                       // Optional override; 0 = auto via TimeCurrent()-TimeGMT()

CTrade   g_trade;
datetime g_lastUploadedBarTime = 0;
string   g_normalizedBaseUrl   = "";

//+------------------------------------------------------------------+
//| Validate & normalize configurable HTTPS (or localhost) base URL  |
//+------------------------------------------------------------------+
bool NormalizeAndValidateBaseUrl(string rawUrl, string &outUrl)
{
   string trimmed = rawUrl;
   StringTrimLeft(trimmed);
   StringTrimRight(trimmed);
   while(StringLen(trimmed) > 0 && StringSubstr(trimmed, StringLen(trimmed) - 1, 1) == "/")
      trimmed = StringSubstr(trimmed, 0, StringLen(trimmed) - 1);

   bool isHttps = (StringFind(trimmed, "https://") == 0);
   bool isLocalHttp = (StringFind(trimmed, "http://127.0.0.1") == 0 || StringFind(trimmed, "http://localhost") == 0);
   if(!isHttps && !isLocalHttp)
   {
      Print("DemoBridgeEA ERROR: InpBackendBaseUrl must use https:// (or local http://127.0.0.1 / localhost).");
      return false;
   }
   outUrl = trimmed;
   return true;
}

//+------------------------------------------------------------------+
//| Hard non-overridable DEMO account lock                           |
//+------------------------------------------------------------------+
bool AssertDemoAccountOnly()
{
   long tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(tradeMode != ACCOUNT_TRADE_MODE_DEMO)
   {
      Print("SAFETY ABORT: DemoBridgeEA refuses non-DEMO account! ACCOUNT_TRADE_MODE=", tradeMode);
      return false;
   }
   return true;
}

long BrokerOffsetSeconds()
{
   if(InpBrokerUtcOffsetH != 0)
      return (long)InpBrokerUtcOffsetH * 3600;
   long diff = (long)(TimeCurrent() - TimeGMT());
   return (long)MathRound((double)diff / 900.0) * 900;
}

string FormatIsoUtc(datetime utcTime)
{
   MqlDateTime dt;
   TimeToStruct(utcTime, dt);
   return StringFormat(
      "%04d-%02d-%02dT%02d:%02d:%02dZ",
      dt.year, dt.mon, dt.day, dt.hour, dt.min, dt.sec
   );
}

string TimeframeToApiString(ENUM_TIMEFRAMES tf)
{
   switch(tf)
   {
      case PERIOD_M1:  return "1m";
      case PERIOD_M5:  return "5m";
      case PERIOD_M15: return "15m";
      case PERIOD_M30: return "30m";
      case PERIOD_H1:  return "1h";
      case PERIOD_H4:  return "4h";
      case PERIOD_D1:  return "1d";
      default:         return "1h";
   }
}

//+------------------------------------------------------------------+
//| HTTP helper using built-in MQL5 WebRequest (zero DLLs)           |
//+------------------------------------------------------------------+
int SendBridgeRequest(string method, string path, string jsonBody, string &responseOut)
{
   if(!AssertDemoAccountOnly())
      return -1;

   string url = g_normalizedBaseUrl + path;
   string headers = "Content-Type: application/json\r\nX-MT5-Bridge-Token: " + InpBridgeToken + "\r\n";

   char postData[];
   if(StringLen(jsonBody) > 0)
   {
      int len = StringToCharArray(jsonBody, postData, 0, WHOLE_ARRAY, CP_UTF8);
      if(len > 0 && postData[len - 1] == 0)
         ArrayResize(postData, len - 1);
   }

   char result[];
   string resultHeaders;
   ResetLastError();
   int statusCode = WebRequest(method, url, headers, 10000, postData, result, resultHeaders);
   if(statusCode == -1)
   {
      int err = GetLastError();
      Print("DemoBridgeEA WebRequest failed err=", err, " path=", path);
      return -1;
   }
   responseOut = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return statusCode;
}

//+------------------------------------------------------------------+
//| Minimal JSON field extractors for single pending command object  |
//+------------------------------------------------------------------+
string ExtractJsonRaw(string json, string key)
{
   string needle = "\"" + key + "\":";
   int pos = StringFind(json, needle);
   if(pos < 0)
      return "";
   int start = pos + StringLen(needle);
   while(start < StringLen(json) && StringGetCharacter(json, start) == ' ')
      start++;
   if(start >= StringLen(json))
      return "";
   if(StringGetCharacter(json, start) == '"')
   {
      int endQ = StringFind(json, "\"", start + 1);
      if(endQ < 0) return "";
      return StringSubstr(json, start + 1, endQ - start - 1);
   }
   int endPos = start;
   while(endPos < StringLen(json))
   {
      ushort ch = StringGetCharacter(json, endPos);
      if(ch == ',' || ch == '}' || ch == ']')
         break;
      endPos++;
   }
   return StringSubstr(json, start, endPos - start);
}

//+------------------------------------------------------------------+
//| Report command execution result back to FastAPI                  |
//+------------------------------------------------------------------+
void ReportCommandResult(
   long cmdId,
   string statusStr,
   string ticketStr,
   double filledPrice,
   bool stopConfirmed,
   string errMsg
)
{
   long tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   string payload = StringFormat(
      "{\"account_trade_mode\":%I64d,\"status\":\"%s\",\"broker_ticket\":\"%s\","
      "\"filled_price\":%.5f,\"stop_order_confirmed\":%s,\"error_message\":\"%s\"}",
      tradeMode,
      statusStr,
      ticketStr,
      filledPrice,
      stopConfirmed ? "true" : "false",
      errMsg
   );
   string resp = "";
   SendBridgeRequest("POST", "/api/mt5-ea/commands/" + IntegerToString(cmdId) + "/result", payload, resp);
}

//+------------------------------------------------------------------+
//| Poll & execute demo order with mandatory broker SL + fail-close  |
//+------------------------------------------------------------------+
void PollAndExecutePendingCommand()
{
   if(!AssertDemoAccountOnly())
      return;

   long tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   string path = StringFormat(
      "/api/mt5-ea/commands/pending?account_trade_mode=%I64d&symbol=%s",
      tradeMode, InpSymbol
   );
   string resp = "";
   int code = SendBridgeRequest("GET", path, "", resp);
   if(code != 200 || StringFind(resp, "\"id\":") < 0)
      return;

   // Extract first command object inside "commands":[{...}]
   int objStart = StringFind(resp, "{", StringFind(resp, "\"commands\""));
   int objEnd = StringFind(resp, "}", objStart);
   if(objStart < 0 || objEnd < 0)
      return;
   string cmdObj = StringSubstr(resp, objStart, objEnd - objStart + 1);

   long cmdId = StringToInteger(ExtractJsonRaw(cmdObj, "id"));
   string action = ExtractJsonRaw(cmdObj, "action");
   double qty = StringToDouble(ExtractJsonRaw(cmdObj, "qty"));
   double sl = StringToDouble(ExtractJsonRaw(cmdObj, "stop_loss"));

   if(cmdId <= 0 || qty <= 0.0 || sl <= 0.0)
   {
      if(cmdId > 0)
         ReportCommandResult(cmdId, "failed", "", 0.0, false, "invalid_qty_or_missing_stop_loss");
      return;
   }

   // Normalize volume to broker lot step.
   double volStep = SymbolInfoDouble(InpSymbol, SYMBOL_VOLUME_STEP);
   double volMin  = SymbolInfoDouble(InpSymbol, SYMBOL_VOLUME_MIN);
   double volMax  = SymbolInfoDouble(InpSymbol, SYMBOL_VOLUME_MAX);
   double lots = MathFloor(qty / volStep) * volStep;
   lots = MathMax(volMin, MathMin(volMax, lots));

   int digits = (int)SymbolInfoInteger(InpSymbol, SYMBOL_DIGITS);
   double normSl = NormalizeDouble(sl, digits);

   bool ok = false;
   if(action == "open_long")
      ok = g_trade.Buy(lots, InpSymbol, 0.0, normSl, 0.0, "demo_ea_long");
   else if(action == "open_short")
      ok = g_trade.Sell(lots, InpSymbol, 0.0, normSl, 0.0, "demo_ea_short");
   else
   {
      ReportCommandResult(cmdId, "failed", "", 0.0, false, "unsupported_action");
      return;
   }

   if(!ok)
   {
      ReportCommandResult(cmdId, "failed", "", 0.0, false, "order_send_failed_" + IntegerToString(g_trade.ResultRetcode()));
      return;
   }

   string ticket = IntegerToString(g_trade.ResultOrder());
   double fillPx = g_trade.ResultPrice();

   // VERIFY broker-side stop-loss is attached on the open position; FAIL-CLOSE if missing!
   bool slVerified = false;
   if(PositionSelect(InpSymbol))
   {
      double activeSl = PositionGetDouble(POSITION_SL);
      if(activeSl > 0.0)
      {
         slVerified = true;
      }
      else
      {
         // Attempt immediate PositionModify to attach SL; if that fails, FAIL-CLOSE immediately.
         if(g_trade.PositionModify(InpSymbol, normSl, 0.0) && PositionSelect(InpSymbol))
         {
            slVerified = (PositionGetDouble(POSITION_SL) > 0.0);
         }
      }
   }

   if(!slVerified)
   {
      Print("SAFETY FAIL-CLOSE: Stop-loss not confirmed on ", InpSymbol, "; closing position immediately.");
      g_trade.PositionClose(InpSymbol);
      ReportCommandResult(cmdId, "closed_fail_safe", ticket, fillPx, false, "stop_loss_not_confirmed_fail_closed");
      return;
   }

   ReportCommandResult(cmdId, "filled", ticket, fillPx, true, "");
}

//+------------------------------------------------------------------+
//| Upload strictly CLOSED candles (shift >= 1) in UTC               |
//+------------------------------------------------------------------+
bool UploadClosedCandles(int barCount)
{
   if(!AssertDemoAccountOnly())
      return false;

   MqlRates rates[];
   ArraySetAsSeries(rates, true);
   int copied = CopyRates(InpSymbol, InpTF, 1, barCount, rates);
   if(copied <= 0)
      return false;

   long offsetSec = BrokerOffsetSeconds();
   long tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   string loginStr = IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN));
   string tfStr = TimeframeToApiString(InpTF);

   string items = "";
   for(int i = copied - 1; i >= 0; i--)
   {
      datetime utcOpen = (datetime)((long)rates[i].time - offsetSec);
      string row = StringFormat(
         "{\"open_time_utc\":\"%s\",\"open\":%.5f,\"high\":%.5f,\"low\":%.5f,\"close\":%.5f,\"volume\":%.2f}",
         FormatIsoUtc(utcOpen),
         rates[i].open,
         rates[i].high,
         rates[i].low,
         rates[i].close,
         (double)rates[i].tick_volume
      );
      if(StringLen(items) > 0)
         items += ",";
      items += row;
   }

   string payload = StringFormat(
      "{\"account_trade_mode\":%I64d,\"account_login\":\"%s\",\"symbol\":\"%s\",\"timeframe\":\"%s\",\"candles\":[%s]}",
      tradeMode, loginStr, InpSymbol, tfStr, items
   );

   string resp = "";
   int code = SendBridgeRequest("POST", "/api/mt5-ea/candles", payload, resp);
   if(code == 200)
   {
      g_lastUploadedBarTime = rates[0].time;
      return true;
   }
   return false;
}

int OnInit()
{
   if(!AssertDemoAccountOnly())
   {
      ExpertRemove();
      return INIT_FAILED;
   }
   if(!NormalizeAndValidateBaseUrl(InpBackendBaseUrl, g_normalizedBaseUrl))
   {
      return INIT_PARAMETERS_INCORRECT;
   }
   if(StringLen(InpBridgeToken) == 0)
   {
      Print("DemoBridgeEA ERROR: InpBridgeToken must be configured.");
      return INIT_PARAMETERS_INCORRECT;
   }

   SymbolSelect(InpSymbol, true);
   EventSetTimer(MathMax(InpPollIntervalSec, 1));
   UploadClosedCandles(InpHistoryBars);
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
}

void OnTimer()
{
   if(!AssertDemoAccountOnly())
   {
      ExpertRemove();
      return;
   }

   datetime latestClosedBar = iTime(InpSymbol, InpTF, 1);
   if(latestClosedBar > 0 && latestClosedBar != g_lastUploadedBarTime)
   {
      UploadClosedCandles(5);
   }
   PollAndExecutePendingCommand();
}
//+------------------------------------------------------------------+
