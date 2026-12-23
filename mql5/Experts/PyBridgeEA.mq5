//+------------------------------------------------------------------+
//|                                                  PyBridgeEA.mq5 |
//|   Receives signals from the Python side and executes them safely |
//+------------------------------------------------------------------+
#property copyright "James Albert"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>
#include <Trade\SymbolInfo.mqh>

//==================================================================
// Inputs
//==================================================================
input group "Identity"
input ulong  InpMagic               = 20260101;
input int    InpMagicCount          = 10;   // magics InpMagic .. +count-1 are ours (one per strategy)
input string InpNamespace           = "mt5bot";

input group "Safety"
input bool   InpDryRun              = true;
input double InpMaxLotPerOrder      = 0.50;
input int    InpMaxPositions        = 2;
input double InpMaxDailyLossPct     = 3.0;
input double InpMinMarginLevel      = 300.0;
input int    InpSignalMaxAgeSec     = 120;
input int    InpMaxSpreadMult       = 3;

input group "Position management"
input int    InpBreakEvenPoints     = 0;
input int    InpTrailStart          = 0;
input int    InpTrailDistance       = 0;

input group "Timing"
input int    InpTimerMs             = 500;
input int    InpHeartbeatTimeout    = 30;

//==================================================================
// Globals
//==================================================================
CTrade        trade;
CPositionInfo position;
CSymbolInfo   sym;

string   g_dir_in;
string   g_dir_out;
datetime g_day = 0;
double   g_day_start_equity = 0.0;
bool     g_halted = false;
datetime g_last_heartbeat = 0;

#define SEEN_CAPACITY 256
string g_seen[SEEN_CAPACITY];
int    g_seen_pos = 0;

#define SPREAD_SAMPLES 200
double g_spread_history[SPREAD_SAMPLES];
int    g_spread_count = 0;
int    g_spread_pos = 0;

//==================================================================
// Lifecycle
//==================================================================
int OnInit()
{
   g_dir_in  = InpNamespace + "\\to_ea";
   g_dir_out = InpNamespace + "\\to_py";

   if(!sym.Name(_Symbol))
      return(INIT_FAILED);

   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(20);
   trade.SetTypeFillingBySymbol(_Symbol);
   trade.LogLevel(LOG_LEVEL_ERRORS);

   if(!EventSetMillisecondTimer(InpTimerMs))
   {
      Print("cannot start the timer");
      return(INIT_FAILED);
   }

   ResetDay();
   PrintFormat("PyBridgeEA ready on %s, magic=%I64u, dry_run=%s",
               _Symbol, InpMagic, InpDryRun ? "YES" : "NO");
   return(INIT_SUCCEEDED);
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   PrintFormat("PyBridgeEA stopped, reason=%d", reason);
}

void OnTimer()
{
   RollDay();
   EnforceDailyLoss();
   PollCommands();
   ReportStatus();
}

void OnTick()
{
   NoteSpread();
   ManagePositions();
}

//==================================================================
// Minimal JSON reader for the flat messages we control
//==================================================================
string JsonString(const string json, const string key,
                  const string fallback = "")
{
   string needle = "\"" + key + "\"";
   int k = StringFind(json, needle);
   if(k < 0) return(fallback);

   int colon = StringFind(json, ":", k + StringLen(needle));
   if(colon < 0) return(fallback);

   int q1 = StringFind(json, "\"", colon + 1);
   if(q1 < 0) return(fallback);
   int q2 = StringFind(json, "\"", q1 + 1);
   if(q2 < 0) return(fallback);

   return(StringSubstr(json, q1 + 1, q2 - q1 - 1));
}

double JsonNumber(const string json, const string key,
                  const double fallback = 0.0)
{
   string needle = "\"" + key + "\"";
   int k = StringFind(json, needle);
   if(k < 0) return(fallback);

   int colon = StringFind(json, ":", k + StringLen(needle));
   if(colon < 0) return(fallback);

   string buffer = "";
   for(int i = colon + 1; i < StringLen(json); i++)
   {
      ushort c = StringGetCharacter(json, i);
      if(c == ' ') continue;
      bool numeric = (c >= '0' && c <= '9') || c == '-' || c == '+'
                     || c == '.' || c == 'e' || c == 'E';
      if(!numeric) break;
      buffer += ShortToString(c);
   }
   if(StringLen(buffer) == 0) return(fallback);
   return(StringToDouble(buffer));
}

//==================================================================
// File helpers
//==================================================================
bool ReadTextFile(const string relative, string &content)
{
   content = "";
   int handle = FileOpen(relative,
                         FILE_READ | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return(false);

   while(!FileIsEnding(handle))
      content += FileReadString(handle);

   FileClose(handle);
   return(true);
}

bool WriteTextFile(const string relative, const string content)
{
   string temporary = relative + ".tmp";
   int handle = FileOpen(temporary,
                         FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(handle == INVALID_HANDLE)
      return(false);

   FileWriteString(handle, content);
   FileFlush(handle);
   FileClose(handle);

   if(!FileMove(temporary, FILE_COMMON, relative,
                FILE_COMMON | FILE_REWRITE))
   {
      FileDelete(temporary, FILE_COMMON);
      return(false);
   }
   return(true);
}

bool AlreadyProcessed(const string message_id)
{
   if(StringLen(message_id) == 0)
      return(false);

   for(int i = 0; i < SEEN_CAPACITY; i++)
      if(g_seen[i] == message_id)
         return(true);

   g_seen[g_seen_pos] = message_id;
   g_seen_pos = (g_seen_pos + 1) % SEEN_CAPACITY;
   return(false);
}

//==================================================================
// Reading commands from the Python side
//==================================================================
void PollCommands()
{
   string filename;
   long search = FileFindFirst(g_dir_in + "\\*.json", filename, FILE_COMMON);
   if(search == INVALID_HANDLE)
      return;

   int processed = 0;
   do
   {
      string full = g_dir_in + "\\" + filename;
      string content;

      if(ReadTextFile(full, content))
         HandleMessage(content);

      FileDelete(full, FILE_COMMON);

      processed++;
      if(processed >= 20)      // bound the work done in one timer tick
         break;
   }
   while(FileFindNext(search, filename));

   FileFindClose(search);
}

void HandleMessage(const string json)
{
   string id   = JsonString(json, "id");
   string type = JsonString(json, "type");

   if(AlreadyProcessed(id))
      return;

   g_last_heartbeat = TimeCurrent();

   if(type == "heartbeat")
      return;

   if(type == "close_all")
   {
      // payload.symbol limits the close to one symbol; empty closes all.
      // payload.magic limits it to one strategy; absent or 0 closes all ours.
      string target = JsonString(json, "symbol");
      ulong  magic  = (ulong)JsonNumber(json, "magic");
      if(magic != 0 && !IsOwnMagic(magic))
      {
         Reply(id, false, StringFormat("magic %I64u is not ours", magic));
         return;
      }
      CloseOwn(target, magic);
      Reply(id, true, (StringLen(target) > 0
                       ? "closed positions on " + target
                       : "closed all positions")
                      + (magic != 0 ? StringFormat(" magic %I64u", magic) : ""));
      return;
   }

   if(type == "signal")
   {
      ExecuteSignal(json, id);
      return;
   }

   PrintFormat("unknown message type: %s", type);
}

void ExecuteSignal(const string json, const string id)
{
   string symbol = JsonString(json, "symbol");
   string side   = JsonString(json, "side");
   double volume = JsonNumber(json, "volume");
   double sl_pts = JsonNumber(json, "sl_points");
   double tp_pts = JsonNumber(json, "tp_points");
   ulong  magic  = (ulong)JsonNumber(json, "magic");
   if(magic == 0)
      magic = InpMagic;

   string reason;
   if(!IsOwnMagic(magic))
   {
      reason = StringFormat("magic %I64u outside %I64u..%I64u", magic,
                            InpMagic, InpMagic + InpMagicCount - 1);
      PrintFormat("rejected %s %s: %s", side, symbol, reason);
      Reply(id, false, reason);
      return;
   }
   if(!PassesGuards(symbol, side, volume, reason))
   {
      PrintFormat("rejected %s %s: %s", side, symbol, reason);
      Reply(id, false, reason);
      return;
   }

   ENUM_ORDER_TYPE type = (side == "buy") ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;

   if(InpDryRun)
   {
      PrintFormat("DRY RUN: would %s %.2f %s sl=%.0f tp=%.0f magic=%I64u",
                  side, volume, symbol, sl_pts, tp_pts, magic);
      Reply(id, true, "dry run");
      return;
   }

   trade.SetExpertMagicNumber(magic);
   bool ok = OpenPosition(symbol, type, volume, sl_pts, tp_pts);
   trade.SetExpertMagicNumber(InpMagic);
   Reply(id, ok, ok ? "executed" : "execution failed");
}

//==================================================================
// Guards: nothing from outside is trusted
//==================================================================
bool PassesGuards(const string symbol, const string side,
                  double &volume, string &reason)
{
   reason = "";

   if(g_halted)
   {
      reason = "trading halted by the daily loss limit";
      return(false);
   }
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED))
   {
      reason = "AutoTrading is switched off";
      return(false);
   }
   if(side != "buy" && side != "sell")
   {
      reason = "unknown side: " + side;
      return(false);
   }
   if(!SymbolSelect(symbol, true))
   {
      reason = "symbol unavailable: " + symbol;
      return(false);
   }

   ENUM_SYMBOL_TRADE_MODE mode =
      (ENUM_SYMBOL_TRADE_MODE)SymbolInfoInteger(symbol, SYMBOL_TRADE_MODE);
   if(mode != SYMBOL_TRADE_MODE_FULL)
   {
      reason = "symbol is not fully tradable right now";
      return(false);
   }

   volume = NormalizeVolume(symbol, volume);
   if(volume <= 0.0)
   {
      reason = "volume normalises to zero";
      return(false);
   }
   if(volume > InpMaxLotPerOrder)
   {
      reason = StringFormat("volume %.2f above the cap %.2f",
                            volume, InpMaxLotPerOrder);
      return(false);
   }
   if(CountOwn() >= InpMaxPositions)
   {
      reason = "position limit reached";
      return(false);
   }

   double level = AccountInfoDouble(ACCOUNT_MARGIN_LEVEL);
   if(level > 0.0 && level < InpMinMarginLevel)
   {
      reason = StringFormat("margin level %.0f%% below the floor", level);
      return(false);
   }

   double spread = (double)SymbolInfoInteger(symbol, SYMBOL_SPREAD);
   // The spread history is sampled on the chart symbol only; other
   // symbols rely on the spread filter in the Python strategy.
   double typical = (symbol == _Symbol) ? TypicalSpread() : 0.0;
   if(typical > 0.0 && spread > typical * InpMaxSpreadMult)
   {
      reason = StringFormat("spread %.0f is %.1fx typical",
                            spread, spread / typical);
      return(false);
   }

   return(true);
}

double NormalizeVolume(const string symbol, const double volume)
{
   double vmin = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(symbol, SYMBOL_VOLUME_MAX);
   double step = SymbolInfoDouble(symbol, SYMBOL_VOLUME_STEP);
   if(step <= 0.0)
      return(volume);

   double lots = MathFloor(volume / step + 1e-9) * step;
   lots = MathMin(lots, vmax);
   if(lots < vmin)
      lots = 0.0;
   return(NormalizeDouble(lots, 2));
}

bool IsOwnMagic(const ulong magic)
{
   return(magic >= InpMagic && magic < InpMagic + (ulong)MathMax(InpMagicCount, 1));
}

int CountOwn()
{
   int count = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
      if(position.SelectByIndex(i) && IsOwnMagic(position.Magic()))
         count++;
   return(count);
}

void NoteSpread()
{
   g_spread_history[g_spread_pos] =
      (double)SymbolInfoInteger(_Symbol, SYMBOL_SPREAD);
   g_spread_pos = (g_spread_pos + 1) % SPREAD_SAMPLES;
   if(g_spread_count < SPREAD_SAMPLES)
      g_spread_count++;
}

double TypicalSpread()
{
   if(g_spread_count < 20)
      return(0.0);

   double copy[];
   ArrayResize(copy, g_spread_count);
   ArrayCopy(copy, g_spread_history, 0, 0, g_spread_count);
   ArraySort(copy);
   return(copy[g_spread_count / 2]);
}

//==================================================================
// Execution and position management
//==================================================================
bool OpenPosition(const string symbol, const ENUM_ORDER_TYPE type,
                  const double volume, const double sl_points,
                  const double tp_points)
{
   MqlTick tick;
   if(!SymbolInfoTick(symbol, tick))
      return(false);

   // Filling rules can differ between symbols
   trade.SetTypeFillingBySymbol(symbol);

   int digits = (int)SymbolInfoInteger(symbol, SYMBOL_DIGITS);
   double point = SymbolInfoDouble(symbol, SYMBOL_POINT);
   int stops = (int)SymbolInfoInteger(symbol, SYMBOL_TRADE_STOPS_LEVEL);
   double min_distance = (stops + 1) * point;

   bool is_buy = (type == ORDER_TYPE_BUY);
   double price = is_buy ? tick.ask : tick.bid;

   double sl = 0.0, tp = 0.0;
   if(sl_points > 0.0)
   {
      double distance = MathMax(sl_points * point, min_distance);
      sl = is_buy ? price - distance : price + distance;
      sl = NormalizeDouble(sl, digits);
   }
   if(tp_points > 0.0)
   {
      double distance = MathMax(tp_points * point, min_distance);
      tp = is_buy ? price + distance : price - distance;
      tp = NormalizeDouble(tp, digits);
   }

   if(sl <= 0.0)
   {
      Print("refusing to open without a stop loss");
      return(false);
   }

   bool ok = is_buy
             ? trade.Buy(volume, symbol, 0.0, sl, tp, "py")
             : trade.Sell(volume, symbol, 0.0, sl, tp, "py");

   if(!ok)
      PrintFormat("order failed: retcode=%d %s",
                  trade.ResultRetcode(), trade.ResultRetcodeDescription());

   return(ok);
}

void CloseOwn(const string only_symbol = "", const ulong only_magic = 0)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!position.SelectByIndex(i) || !IsOwnMagic(position.Magic()))
         continue;
      if(only_magic != 0 && position.Magic() != only_magic)
         continue;
      if(StringLen(only_symbol) > 0 && position.Symbol() != only_symbol)
         continue;
      if(!trade.PositionClose(position.Ticket()))
         PrintFormat("close failed ticket=%I64u retcode=%d",
                     position.Ticket(), trade.ResultRetcode());
   }
}

void ManagePositions()
{
   if(InpBreakEvenPoints <= 0 && InpTrailDistance <= 0)
      return;
   if(!sym.RefreshRates())
      return;

   int stops = (int)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL);
   double min_distance = (stops + 1) * sym.Point();

   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      if(!position.SelectByIndex(i))
         continue;
      if(position.Symbol() != _Symbol || !IsOwnMagic(position.Magic()))
         continue;

      bool is_buy = (position.PositionType() == POSITION_TYPE_BUY);
      double market = is_buy ? sym.Bid() : sym.Ask();
      double opened = position.PriceOpen();
      double current_sl = position.StopLoss();
      double profit_points = is_buy
                             ? (market - opened) / sym.Point()
                             : (opened - market) / sym.Point();

      if(InpBreakEvenPoints > 0 && profit_points >= InpBreakEvenPoints)
      {
         double be = NormalizeDouble(opened, sym.Digits());
         bool needed = is_buy ? (current_sl < be)
                              : (current_sl > be || current_sl == 0.0);
         if(needed && MathAbs(market - be) >= min_distance)
            trade.PositionModify(position.Ticket(), be,
                                 position.TakeProfit());
      }

      if(InpTrailDistance > 0 && profit_points >= InpTrailStart)
      {
         double distance = MathMax(InpTrailDistance * sym.Point(),
                                   min_distance);
         double candidate = is_buy
                            ? NormalizeDouble(market - distance, sym.Digits())
                            : NormalizeDouble(market + distance, sym.Digits());

         bool improves = is_buy
                         ? (current_sl == 0.0 || candidate > current_sl)
                         : (current_sl == 0.0 || candidate < current_sl);
         if(improves)
            trade.PositionModify(position.Ticket(), candidate,
                                 position.TakeProfit());
      }
   }
}

//==================================================================
// Daily risk, status and replies
//==================================================================
void ResetDay()
{
   MqlDateTime now;
   TimeToStruct(TimeCurrent(), now);
   now.hour = 0; now.min = 0; now.sec = 0;

   g_day = StructToTime(now);
   g_day_start_equity = AccountInfoDouble(ACCOUNT_EQUITY);
   g_halted = false;
}

void RollDay()
{
   MqlDateTime now;
   TimeToStruct(TimeCurrent(), now);
   now.hour = 0; now.min = 0; now.sec = 0;
   if(StructToTime(now) != g_day)
      ResetDay();
}

void EnforceDailyLoss()
{
   if(g_day_start_equity <= 0.0 || g_halted)
      return;

   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   double drop = (g_day_start_equity - equity) / g_day_start_equity * 100.0;

   if(drop >= InpMaxDailyLossPct)
   {
      g_halted = true;
      PrintFormat("DAILY LOSS LIMIT: %.2f%%, closing everything", drop);
      CloseOwn();
      SendNotification(StringFormat("[%s] daily loss %.2f%% hit",
                                    _Symbol, drop));
   }
}

void Reply(const string request_id, const bool ok, const string note)
{
   string payload = StringFormat(
      "{\"type\":\"ack\",\"id\":\"%s_ack\",\"version\":1,"
      "\"payload\":{\"request_id\":\"%s\",\"ok\":%s,\"note\":\"%s\","
      "\"balance\":%.2f,\"equity\":%.2f,\"positions\":%d}}",
      request_id, request_id, ok ? "true" : "false", note,
      AccountInfoDouble(ACCOUNT_BALANCE),
      AccountInfoDouble(ACCOUNT_EQUITY), CountOwn());

   WriteTextFile(g_dir_out + "\\ack_" + request_id + ".json", payload);
}

datetime g_last_status = 0;

void ReportStatus()
{
   if(TimeCurrent() - g_last_status < 10)
      return;
   g_last_status = TimeCurrent();

   string payload = StringFormat(
      "{\"type\":\"status\",\"id\":\"st\",\"version\":1,"
      "\"payload\":{\"symbol\":\"%s\",\"equity\":%.2f,\"positions\":%d,"
      "\"halted\":%s,\"spread\":%d,\"trade_allowed\":%s}}",
      _Symbol, AccountInfoDouble(ACCOUNT_EQUITY), CountOwn(),
      g_halted ? "true" : "false",
      (int)SymbolInfoInteger(_Symbol, SYMBOL_SPREAD),
      TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) ? "true" : "false");

   WriteTextFile(g_dir_out + "\\status.json", payload);
}
