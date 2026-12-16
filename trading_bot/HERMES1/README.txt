HERMES1 — this version of HERMES, as an MT5 Expert Advisor.

What it is
  Drag HERMES1 onto one chart. It trades that symbol only, on the account
  that terminal is already logged into. It does not contain an account number
  or a password, and it never switches the terminal to another account.

Load it
  1. Log into your own account in MT5. Do not use someone else's login.
  2. Enable Algo Trading (the toolbar button).
  3. Navigator, Expert Advisors, HERMES1. Drag it onto the symbol you want.
  4. In the dialog, tick Allow DLL imports. That is how the EA starts the engine.
  5. Set Engine folder to your copy of the trading_bot folder.
     There is no default. Each PC sets its own folder.
  6. One chart is one instance. Attach it to another symbol for another instance.

Duplicates
  Copy HERMES1.ex5 (or compile HERMES1.mq5) into that terminal's MQL5\Experts.
  Copy the trading_bot folder with it, without this PC's credential files.
  Point Engine folder at that copy. The EA uses the account logged in there.
  A different account gets its own journal and learning file under hermes1_logs.

Removing the EA leaves open trades open. It does not close them.
