"""Literal TeX fixtures shared by reply transport and real-browser regressions."""

VANDERMONDE = r"""\begin{vmatrix}
1 & 1 & \cdots & 1 \\
x_1 & x_2 & \cdots & x_n \\
\vdots & \vdots & \ddots & \vdots \\
x_1^{n-1} & x_2^{n-1} & \cdots & x_n^{n-1}
\end{vmatrix}"""

MULTILINE_INLINE = '$' + VANDERMONDE + '$'
DISPLAY_MATRIX = '$$\n' + VANDERMONDE + '\n$$'
