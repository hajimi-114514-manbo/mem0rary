def is_prime(n):
    if n < 2:
        return False
    i = 3
    while i * i <= n:
        if n % i == 0:
            return False
        i += 2
    return True

target = 1299709
count = 0
rank = None
for n in range(2, target + 1):
    if is_prime(n):
        count += 1
        if n == target:
            rank = count
print(rank)