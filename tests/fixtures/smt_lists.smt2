; Several list and string specs in one file, sharing a helper.
(set-logic ALL)

; Shared by every block below: `i` is a valid index of `xs`.
(define-fun in_bounds ((xs (Seq Int)) (i Int)) Bool
  (and (<= 0 i) (< i (seq.len xs))))

(set-info :custodes-function "list_max")
(declare-const xs (Seq Int))
(declare-const result Int)
(assert (! (> (seq.len xs) 0) :named pre_nonempty))
(assert (! (forall ((i Int)) (=> (in_bounds xs i) (>= result (seq.nth xs i))))
           :named post_upper_bound))
(assert (! (exists ((i Int)) (and (in_bounds xs i) (= result (seq.nth xs i))))
           :named post_attained))

(set-info :custodes-function "is_sorted")
(declare-const xs (Seq Int))
(declare-const result Bool)
; A block-local helper that mentions the block parameter `xs`.
(define-fun ordered_at ((i Int)) Bool (<= (seq.nth xs i) (seq.nth xs (+ i 1))))
(assert (= result (forall ((i Int)) (=> (and (<= 0 i) (in_bounds xs (+ i 1))) (ordered_at i)))))
(check-sat)

(set-info :custodes-function "greet")
(declare-const name String)
(declare-const result String)
(set-info :custodes-nondeterministic "false")
(assert (! (> (str.len name) 0) :named requires_name))
(assert (! (= result (str.++ "Hello, " name "!")) :named ensures_greeting))
