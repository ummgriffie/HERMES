//+------------------------------------------------------------------+
//| HERMES1.mq5                                                      |
//| This version of HERMES, one chart symbol, this terminal's account|
//| No account number and no password are stored in this file.       |
//+------------------------------------------------------------------+
#property copyright "HERMES1"
#property version   "1.00"
#property description "HERMES1 trades the chart symbol on the account this terminal is logged into."
#property description "It does not switch accounts. Allow DLL imports must be ticked so it can start the engine."

#import "shell32.dll"
int ShellExecuteW(int hwnd, string lpOperation, string lpFile, string lpParameters, string lpDirectory, int nShowCmd);
#import

input string InpEngineFolder = ""; // Folder that contains hermes1.py. Set this to your trading_bot folder.

string g_key;
string g_status = "starting";
int g_launched = 0;

string SafeSymbol(string symbol)
{
   string up = symbol;
   StringToUpper(up);
   string out = "";
   int n = StringLen(up);
   for(int i = 0; i < n; i++)
   {
      ushort ch = StringGetCharacter(up, i);
      if((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9'))
         out += ShortToString(ch);
      else
         out += "_";
   }
   return out;
}

string InstanceKey()
{
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   return "HERMES1_" + IntegerToString(login) + "_" + SafeSymbol(_Symbol);
}

void WriteCommon(string name, string text)
{
   int handle = FileOpen(name, FILE_COMMON | FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(handle == INVALID_HANDLE)
      return;
   FileWriteString(handle, text);
   FileClose(handle);
}

string ReadCommon(string name)
{
   int handle = FileOpen(name, FILE_COMMON | FILE_READ | FILE_TXT | FILE_ANSI);
   if(handle == INVALID_HANDLE)
      return "";
   string text = "";
   while(!FileIsEnding(handle))
   {
      text += FileReadString(handle);
      if(!FileIsEnding(handle))
         text += "\n";
   }
   FileClose(handle);
   return text;
}

void TouchClaim()
{
   WriteCommon(g_key + "_claim.txt", IntegerToString((int)TimeCurrent()));
   WriteCommon(g_key + "_heartbeat.txt", IntegerToString((int)TimeCurrent()));
}

void ClearStop()
{
   FileDelete(g_key + "_stop.flag", FILE_COMMON);
}

void MarkStopped()
{
   WriteCommon(g_key + "_stop.flag", "detached");
   FileDelete(g_key + "_claim.txt", FILE_COMMON);
   FileDelete(g_key + "_heartbeat.txt", FILE_COMMON);
}

void Paint()
{
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   string server = AccountInfoString(ACCOUNT_SERVER);
   string line = "HERMES1  " + _Symbol + "  account " + IntegerToString(login) + "  " + server;
   Comment(line + "\n" + g_status + "\nOpen trades stay open if you remove this EA.");
   if(ObjectFind(0, "HERMES1_TAG") < 0)
   {
      ObjectCreate(0, "HERMES1_TAG", OBJ_LABEL, 0, 0, 0);
      ObjectSetInteger(0, "HERMES1_TAG", OBJPROP_CORNER, CORNER_LEFT_UPPER);
      ObjectSetInteger(0, "HERMES1_TAG", OBJPROP_XDISTANCE, 12);
      ObjectSetInteger(0, "HERMES1_TAG", OBJPROP_YDISTANCE, 18);
      ObjectSetString(0, "HERMES1_TAG", OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, "HERMES1_TAG", OBJPROP_FONTSIZE, 12);
   }
   ObjectSetInteger(0, "HERMES1_TAG", OBJPROP_COLOR, clrOrange);
   ObjectSetString(0, "HERMES1_TAG", OBJPROP_TEXT, line);
   if(ObjectFind(0, "HERMES1_SUB") < 0)
   {
      ObjectCreate(0, "HERMES1_SUB", OBJ_LABEL, 0, 0, 0);
      ObjectSetInteger(0, "HERMES1_SUB", OBJPROP_CORNER, CORNER_LEFT_UPPER);
      ObjectSetInteger(0, "HERMES1_SUB", OBJPROP_XDISTANCE, 12);
      ObjectSetInteger(0, "HERMES1_SUB", OBJPROP_YDISTANCE, 38);
      ObjectSetString(0, "HERMES1_SUB", OBJPROP_FONT, "Consolas");
      ObjectSetInteger(0, "HERMES1_SUB", OBJPROP_FONTSIZE, 10);
   }
   ObjectSetInteger(0, "HERMES1_SUB", OBJPROP_COLOR, clrLimeGreen);
   ObjectSetString(0, "HERMES1_SUB", OBJPROP_TEXT, g_status);
}

int StartEngine()
{
   string bat = InpEngineFolder + "\\HERMES1\\start_hermes1.bat";
   string heartbeat = g_key + "_heartbeat.txt";
   string stopfile = g_key + "_stop.flag";
   string status = g_key + "_status.txt";
   // Paths the engine reads are the Common Files names. The bat receives the
   // full Common Files path so a second terminal cannot attach to the wrong one.
   string common = TerminalInfoString(TERMINAL_COMMONDATA_PATH) + "\\Files\\";
   string terminal = TerminalInfoString(TERMINAL_PATH);
   string params = "\"" + _Symbol + "\" "
                   + IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN)) + " \""
                   + common + heartbeat + "\" \""
                   + common + stopfile + "\" \""
                   + common + status + "\" \""
                   + terminal + "\"";
   int code = ShellExecuteW(0, "open", bat, params, InpEngineFolder, 0);
   return code;
}

int OnInit()
{
   if(AccountInfoInteger(ACCOUNT_LOGIN) <= 0)
   {
      g_status = "Not logged into an account. HERMES1 will not pick one.";
      Paint();
      return INIT_FAILED;
   }
   if(StringLen(InpEngineFolder) < 3)
   {
      g_status = "Set Engine folder to your trading_bot folder, then reattach.";
      Paint();
      return INIT_FAILED;
   }
   g_key = InstanceKey();
   ClearStop();
   TouchClaim();
   g_launched = StartEngine();
   if(g_launched > 32)
      g_status = "Engine started for this chart. Allow DLL imports is on.";
   else
      g_status = "Engine did not start (code " + IntegerToString(g_launched) + "). Tick Allow DLL imports and check the Engine folder.";
   EventSetTimer(5);
   Paint();
   return INIT_SUCCEEDED;
}

void OnTimer()
{
   TouchClaim();
   string reported = ReadCommon(g_key + "_status.txt");
   if(StringLen(reported) > 0)
      g_status = reported;
   Paint();
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   MarkStopped();
   ObjectDelete(0, "HERMES1_TAG");
   ObjectDelete(0, "HERMES1_SUB");
   Comment("");
}

void OnTick()
{
   // Orders are placed by the engine, not by this chart file, so two copies
   // cannot both send from MQL5. The claim file tells the basket bot to skip
   // this symbol while this EA is attached.
}
