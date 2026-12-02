# 一 import data 套件就裝上網路備援：主要網路連不上外面時，自動改從其他網卡出去（見 data/net.py）
from data import net as _net

_net.install()
