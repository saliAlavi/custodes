; The withdraw contract of examples/withdraw.py in Custodes' SMT-LIB2 convention.
; `custodes audit examples/withdraw.smt2` checks the spec alone (there is no
; implementation to verify or mutate), and
; `custodes diff examples/withdraw.py examples/withdraw.smt2` proves the two
; contracts equivalent.
(set-logic ALL)
(set-info :custodes-function "withdraw")     ; starts a function block
(declare-const balance Int)                  ; parameters, in order
(declare-const amount Int)
(declare-const result Int)                   ; the return value
(assert (! (>= balance 0) :named pre_balance_nonneg))
(assert (! (> amount 0) :named pre_amount_pos))
(assert (! (>= result 0) :named post_nonneg))
(assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
(assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
