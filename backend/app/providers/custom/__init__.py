"""Drop custom Python provider modules into this folder (`backend/app/providers/custom/`).
Any non-underscore `*.py` file containing a subclass of `BasePriceProvider` is automatically
discovered and registered at startup — so your Personal Agent can add monitors for 12306,
Ctrip, TableCheck, OMAKASE, or any niche website without editing core code!
"""
