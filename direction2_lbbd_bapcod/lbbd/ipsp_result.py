from __future__ import annotations
from dataclasses import dataclass
from math import ceil


@dataclass
class BCPResult:
    status:str
    lower_bound:float|None
    upper_bound:float|None
    E1:list|None
    E2:list|None
    stats:dict


def e1_dominance_bound(I,t,s):
    return ceil((I.total_demand(t,s)-1e-10)/I.q1)
