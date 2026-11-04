# Rust Ownership

## Ownership rules
Each value has one owner; when the owner goes out of scope the value is dropped.

## Borrowing
Any number of shared references `&T` OR exactly one mutable reference `&mut T`,
never both at the same time. References must not outlive the data (lifetimes).

## Common errors
- E0502: cannot borrow as mutable because it is also borrowed as immutable.
- E0382: use of moved value; clone or borrow instead.
