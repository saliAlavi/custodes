; clamp(x, lo, hi) over the reals.  There is no function marker, so the
; block is named after the file stem.
(declare-const x Real)
(declare-const lo Real)
(declare-const hi Real)
(declare-const result Real)
(assert (<= lo hi))
(assert (and (<= lo result) (<= result hi)))
(assert (=> (and (<= lo x) (<= x hi)) (= result x)))
(exit)
