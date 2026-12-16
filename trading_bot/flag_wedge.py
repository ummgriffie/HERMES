"""Bull and bear flags, and rising and falling wedges, on completed bars.

Places no orders. A signal at bar i uses only bars up to and including i.

Flag (textbook continuation)
  Pole: 8 bars, net move at least 2 ATR, most closes in that direction,
  and the extreme sits at the end of the pole.
  Flag: the next 8 bars give back 12% to 50% of the pole and do not
  already break it. The pause is not a new impulse.
  Entry bar: a close through the flag, in the pole's direction, that has
  not already run 0.5 ATR past the flag.

Wedge
  Two confirmed swing highs and two confirmed swing lows inside the last
  36 bars. A swing is known only 2 bars after it prints.
  Rising: both lines slope up and converge. Textbook trade is the break down.
  Falling: both lines slope down and converge. Textbook trade is the break up.
  The prior close is still inside the lines. This bar closes outside.

The loose flag (6-bar pole, 10-bar flag, 1.5 ATR, retrace to 62%) is a
pre-declared sensitivity, not a setting chosen after the replay.
"""
import numpy as np

POLE = 8
FLAG = 8
RETRACE = (0.12, 0.50)
MIN_POLE_ATR = 2.0
LOOSE = dict(pole=6, flag=10, retrace=(0.12, 0.62), min_pole_atr=1.5)
WEDGE_K = 2
WEDGE_WINDOW = 36
