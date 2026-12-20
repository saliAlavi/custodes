; The shipping contract of shipping.py, in SMT-LIB2.
(set-info :custodes-function "shipping")
(declare-const total Int)
(declare-const result Int)
(assert (! (>= total 0) :named pre_total))
(assert (! (=> (>= total 50) (= result 0)) :named post_free))
(assert (! (=> (<= total 50) (= result 7)) :named post_paid))
