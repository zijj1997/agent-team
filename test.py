import sys
def main():
    input = sys.stdin.read
    data = input().split()
    n = int(data[0])
    k = int(data[1])
    a = list(map(int, data[2:2+n]))
    f1 = dict()
    f1[0] = 0
    p1 = 0
    ans = -1
    for i in range(n):
        p1 += a[i] - k
        if p1 in f1:
            len = (i+1) - f1[p1]
            if len > ans:
                ans = len
            else:
                f1[p1] = i+1
    print(ans)
if __name__=="__main__":
    main()
