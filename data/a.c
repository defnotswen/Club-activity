#include <stdio.h>
int main()
{
    int a = 5, b = 10;
    if (a++ == 5 && ++b == 12) 
    {
        printf("Match: ");
    }
    printf("%d %d", a, b);
 }
