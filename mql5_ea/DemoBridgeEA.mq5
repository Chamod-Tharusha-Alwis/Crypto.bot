//+------------------------------------------------------------------+
//|                                                 DemoBridgeEA.mq5 |
//|     DEMO-ONLY Local MQL5 Bridge for XAUUSD History & Execution   |
//|  NEVER ALLOWS REAL-MONEY ACCOUNTS (ACCOUNT_TRADE_MODE_DEMO ONLY) |
//+------------------------------------------------------------------+
#property copyright "Algo Trading Platform (DEMO ONLY)"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>

input string InpBackendBaseUrl   = "http://127.0.0.1:8000"; // Must be whitelisted in MT5 Tools->Options->Expert Advisors
input string InpBridgeToken      = "";                      // Match MT5_EA_BRIDGE_TOKEN in .env (never commit)
input string InpSymbol           = "XAUUSD";                // Gold symbol on broker
input ENUM_TIMEFRAMES InpTF      = PERIOD_H1;               // Primary timeframe
input int    InpHistoryBars      = 500;                     // Closed bars to sync on startup
input int    InpPollIntervalSec  = 5;                       // Timer poll interval (seconds)
input int    InpBrokerUtcOffsetH = 0;                       // Optional manual override; 0 = auto via TimeCurrent()-TimeGMT()

CTrade   g_trade;
datetime g_lastUploadedBarTime = 0;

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

//+------------------------------------------------------------------+
//| Compute broker server offset relative to UTC (seconds)           |
//+------------------------------------------------------------------+
long BrokerOffsetSeconds()
{
   if(InpBrokerUtcOffsetH != 0)
      return (long)InpBrokerUtcOffsetH * 3600;
   long diff = (long)(TimeCurrent() - TimeGMT());
   // Round to nearest 15 minutes to avoid clock jitter.
   return (long)MathRound((double)diff / 900.0) * 900;
}

//+------------------------------------------------------------------+
//| Format UTC timestamp as ISO-8601 string                          |
//+------------------------------------------------------------------+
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
//| HTTP helper using built-in MQL5 WebRequest (no DLLs needed)      |
//+------------------------------------------------------------------+
int SendBridgeRequest(string method, string path, string jsonBody, string &responseOut)
{
   if(!AssertDemoAccountOnly())
      return -1;

   string url = InpBackendBaseUrl + path;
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
      Print("DemoBridgeEA WebRequest failed err=", err, " path=", path,
            " (Ensure ", InpBackendBaseUrl, " is allowed in MT5 Options -> Expert Advisors)");
      return -1;
   }
   responseOut = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return statusCode;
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
   // Start at shift=1 so the currently forming bar (shift=0) is NEVER uploaded.
   int copied = CopyRates(InpSymbol, InpTF, 1, barCount, rates);
   if(copied <= 0)
   {
      Print("DemoBridgeEA CopyRates returned ", copied, " err=", GetLastError());
      return false;
   }

   long offsetSec = BrokerOffsetSeconds();
   long tradeMode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   string loginStr = IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN));
   string tfStr = TimeframeToApiString(InpTF);

   string items = "";
   // Iterate oldest -> newest (copied-1 down to 0)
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
      Print("DemoBridgeEA uploaded ", copied, " closed bars for ", InpSymbol, " ", tfStr);
      return true;
   }
   Print("DemoBridgeEA upload failed HTTP=", code, " body=", resp);
   return false;
}

//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
int OnInit()
{
   if(!AssertDemoAccountOnly())
   {
      ExpertRemove();
      return INIT_FAILED;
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

   // Sync newly closed bar whenever a new bar forms.
   datetime latestClosedBar = iTime(InpSymbol, InpTF, 1);
   if(latestClosedBar > 0 && latestClosedBar != g_lastUploadedBarTime)
   {
      UploadClosedCandles(5);
   }
}
//+------------------------------------------------------------------+
