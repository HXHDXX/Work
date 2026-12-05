/* 警告：仅限未装补丁驱动的隔离环境使用。
 * 在补丁版 spi_phytium_v2 下不要绑定 spidev 运行本工具：spidev 的 modalias 不含 "MCP2515"，
 * 不在 modalias 守卫范围，transfer_one 会把 spidev 私有数据误当 spi_mem 解引用（未定义行为，可能内核 Oops）。
 */

#include <stdio.h>
#include <fcntl.h>
#include <unistd.h>
#include <string.h>
#include <sys/ioctl.h>
#include <linux/spi/spidev.h>

int main(int argc, char **argv) {
    const char *dev = argc > 1 ? argv[1] : "/dev/spidev0.0";
    int fd = open(dev, O_RDWR);
    if (fd < 0) { perror("open"); return 1; }
    unsigned char tx[3] = {0x03, 0x0E, 0x00};   /* READ CANSTAT */
    unsigned char rx[3] = {0};
    struct spi_ioc_transfer t;
    memset(&t, 0, sizeof t);
    t.tx_buf = (unsigned long)tx;
    t.rx_buf = (unsigned long)rx;
    t.len = 3;
    t.speed_hz = 10000000;
    t.bits_per_word = 8;
    unsigned char mode = SPI_MODE_0;
    ioctl(fd, SPI_IOC_WR_MODE, &mode);
    ioctl(fd, SPI_IOC_WR_BITS_PER_WORD, &t.bits_per_word);
    ioctl(fd, SPI_IOC_WR_MAX_SPEED_HZ, &t.speed_hz);
    printf("发起 3 字节全双工传输 (READ CANSTAT)...\n"); fflush(stdout);
    int ret = ioctl(fd, SPI_IOC_MESSAGE(1), &t);
    printf("ioctl=%d rx=%02x %02x %02x\n", ret, rx[0], rx[1], rx[2]);
    close(fd);
    return ret < 0;
}
