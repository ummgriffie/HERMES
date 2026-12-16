"""Owns the live Coinbase loop. Started by HERMES. Does not touch the paper book."""
import coinbase_live

coinbase_live.engine_loop(10)
