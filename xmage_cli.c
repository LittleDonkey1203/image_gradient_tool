/*
 * xmage_cli.c
 *
 * 纯 NDK 路径直调 XMAGE 调色:
 *   JPG → OH_ImageSource → PixelmapNative
 *   → OH_EffectFilter("XtStyle") + SetValue(TEMPLATE, T, S, L, ...)
 *   → OH_EffectFilter_Render
 *   → OH_ImagePacker → JPG
 *
 * 用法:
 *   xmage_cli -i in.jpg -o out.jpg --type 1 -T 0.5 -S 0.5 -L 0.5 [-q 95]
 *     --type  : 1..7 (1=自然/ORIGIN, 5=鲜艳/VIVID, 7=黑白/GRAY ...)
 *     -T      : FILTER_XTSTYLE_TEMPERATURE (内部是 hue, 0..1, 默认 0.5)
 *     -S      : FILTER_XTSTYLE_SATURATION (0..1)
 *     -L      : FILTER_XTSTYLE_LIGHTSHADOW (内部是 contrast/luma, 0..1)
 *     -q      : JPEG 质量, 默认 95
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <dlfcn.h>
#include <errno.h>

#include <multimedia/image_effect/image_effect.h>
#include <multimedia/image_effect/image_effect_filter.h>
#include <multimedia/image_effect/image_effect_errors.h>
#include <multimedia/image_framework/image/image_source_native.h>
#include <multimedia/image_framework/image/image_packer_native.h>
#include <multimedia/image_framework/image/pixelmap_native.h>
#include <multimedia/image_framework/image/image_common.h>

#define CHECK(rc, msg) do { if ((rc) != 0) { fprintf(stderr, "[FAIL] %s rc=%d\n", msg, (int)(rc)); return 1; } } while(0)

/* 预加载华为 ext libs + Photos 的私有 so, 使 "XtStyle" filter 在本进程里可用 */
static void preload_libs(void) {
    /* libturbojpeg 要先加载, 因为 libHuaweiImageEditor 硬依赖它 */
    const char* libs[] = {
        "/system/lib64/platformsdk/libimage_effect_ext.so",
        "/system/lib64/platformsdk/libimage_effect_impl.so",
        "/data/app/el1/bundle/public/com.huawei.hmos.photos/libs/arm64/libturbojpeg.so",
        "/data/app/el1/bundle/public/com.huawei.hmos.photos/libs/arm64/libHuaweiImageEditor.so",
        NULL
    };
    for (int i = 0; libs[i]; i++) {
        void* h = dlopen(libs[i], RTLD_NOW | RTLD_GLOBAL);
        if (!h) fprintf(stderr, "[WARN] dlopen(%s): %s\n", libs[i], dlerror());
        else fprintf(stderr, "[+] loaded %s -> %p\n", libs[i], h);
    }
}

static OH_PixelmapNative* load_jpg(const char* path) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) { perror("open input"); return NULL; }

    OH_ImageSourceNative* src = NULL;
    Image_ErrorCode rc = OH_ImageSourceNative_CreateFromFd(fd, &src);
    if (rc != IMAGE_SUCCESS) { fprintf(stderr, "CreateFromFd rc=%d\n", rc); close(fd); return NULL; }

    OH_PixelmapNative* pm = NULL;
    rc = OH_ImageSourceNative_CreatePixelmap(src, NULL, &pm);
    OH_ImageSourceNative_Release(src);
    close(fd);
    if (rc != IMAGE_SUCCESS) { fprintf(stderr, "CreatePixelmap rc=%d\n", rc); return NULL; }
    return pm;
}

static int save_jpg(OH_PixelmapNative* pm, const char* path, int quality) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) { perror("open output"); return -1; }

    OH_ImagePackerNative* packer = NULL;
    Image_ErrorCode rc = OH_ImagePackerNative_Create(&packer);
    if (rc != IMAGE_SUCCESS) { fprintf(stderr, "PackerCreate rc=%d\n", rc); close(fd); return -1; }

    OH_PackingOptions* opts = NULL;
    OH_PackingOptions_Create(&opts);

    Image_MimeType mime = {(char*)"image/jpeg", strlen("image/jpeg")};
    OH_PackingOptions_SetMimeType(opts, &mime);
    uint32_t q = (uint32_t)quality;
    OH_PackingOptions_SetQuality(opts, q);

    rc = OH_ImagePackerNative_PackToFileFromPixelmap(packer, opts, pm, fd);

    OH_PackingOptions_Release(opts);
    OH_ImagePackerNative_Release(packer);
    close(fd);
    if (rc != IMAGE_SUCCESS) { fprintf(stderr, "PackToFile rc=%d\n", rc); return -1; }
    return 0;
}

int main(int argc, char** argv) {
    const char* in_path  = NULL;
    const char* out_path = NULL;
    int template_type = 1;
    float T = 0.5f, S = 0.5f, L = 0.5f;
    int quality = 95;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-i") && i+1 < argc) in_path = argv[++i];
        else if (!strcmp(argv[i], "-o") && i+1 < argc) out_path = argv[++i];
        else if (!strcmp(argv[i], "--type") && i+1 < argc) template_type = atoi(argv[++i]);
        else if (!strcmp(argv[i], "-T") && i+1 < argc) T = (float)atof(argv[++i]);
        else if (!strcmp(argv[i], "-S") && i+1 < argc) S = (float)atof(argv[++i]);
        else if (!strcmp(argv[i], "-L") && i+1 < argc) L = (float)atof(argv[++i]);
        else if (!strcmp(argv[i], "-q") && i+1 < argc) quality = atoi(argv[++i]);
        else { fprintf(stderr, "unknown arg: %s\n", argv[i]); return 2; }
    }
    if (!in_path || !out_path) {
        fprintf(stderr, "usage: %s -i <in.jpg> -o <out.jpg> --type 1..7 "
                        "[-T 0.5] [-S 0.5] [-L 0.5] [-q 95]\n", argv[0]);
        return 2;
    }

    printf("[xmage_cli] %s -> %s\n", in_path, out_path);
    printf("  type=%d  T=%.3f  S=%.3f  L=%.3f  q=%d\n",
           template_type, T, S, L, quality);

    preload_libs();

    /* 1. 读输入 JPG */
    OH_PixelmapNative* input = load_jpg(in_path);
    if (!input) return 1;

    /* 2. 拿输入尺寸, 创建同尺寸空 pixelmap 作为输出 */
    OH_Pixelmap_ImageInfo* info = NULL;
    OH_PixelmapImageInfo_Create(&info);
    OH_PixelmapNative_GetImageInfo(input, info);
    uint32_t w = 0, h = 0;
    OH_PixelmapImageInfo_GetWidth(info, &w);
    OH_PixelmapImageInfo_GetHeight(info, &h);
    OH_PixelmapImageInfo_Release(info);
    printf("[xmage_cli] input: %ux%u\n", w, h);

    OH_Pixelmap_InitializationOptions* init = NULL;
    OH_PixelmapInitializationOptions_Create(&init);
    OH_PixelmapInitializationOptions_SetWidth(init, w);
    OH_PixelmapInitializationOptions_SetHeight(init, h);
    OH_PixelmapInitializationOptions_SetPixelFormat(init, PIXEL_FORMAT_RGBA_8888);

    OH_PixelmapNative* output = NULL;
    Image_ErrorCode irc = OH_PixelmapNative_CreateEmptyPixelmap(init, &output);
    OH_PixelmapInitializationOptions_Release(init);
    if (irc != IMAGE_SUCCESS || !output) {
        fprintf(stderr, "CreateEmptyPixelmap rc=%d\n", irc);
        OH_PixelmapNative_Release(input);
        return 1;
    }

    /* 3. Create filter + SetValue.  如果 type<0 则用 Brightness 做正对照测试. */
    OH_EffectFilter* f = NULL;
    if (template_type < 0) {
        f = OH_EffectFilter_Create("Brightness");
        if (!f) { fprintf(stderr, "Create(\"Brightness\") NULL\n"); return 1; }
        /* Brightness 用 OH_EFFECT_FILTER_INTENSITY_KEY = "FilterIntensity", float -100..100 */
        ImageEffect_Any bv;
        bv.dataType = EFFECT_DATA_TYPE_FLOAT;
        bv.dataValue.floatValue = 50.0f;   /* 把亮度加 50, 肉眼应该明显变亮 */
        ImageEffect_ErrorCode brc = OH_EffectFilter_SetValue(f, "FilterIntensity", &bv);
        printf("  [CTRL] Brightness SetValue(FilterIntensity=50) rc=%d\n", brc);
        ImageEffect_Any back; memset(&back, 0, sizeof(back));
        OH_EffectFilter_GetValue(f, "FilterIntensity", &back);
        printf("  [CTRL] GetValue: type=%d float=%f\n", back.dataType, back.dataValue.floatValue);
        goto render;
    }
    f = OH_EffectFilter_Create("XtStyle");
    if (!f) { fprintf(stderr, "EffectFilter_Create(\"XtStyle\") returned NULL\n"); return 1; }

    {
    ImageEffect_Any v;
    /* 整型 key */
    v.dataType = EFFECT_DATA_TYPE_INT32;
    v.dataValue.int32Value = template_type;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_TEMPLATE", &v);
    v.dataValue.int32Value = 1;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_FORCE_ON", &v);
    v.dataValue.int32Value = 0;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_PROCESS_MODE", &v);

    /* 浮点 key */
    v.dataType = EFFECT_DATA_TYPE_FLOAT;
    v.dataValue.floatValue = T;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_TEMPERATURE", &v);
    v.dataValue.floatValue = S;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_SATURATION", &v);
    v.dataValue.floatValue = L;
    OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_LIGHTSHADOW", &v);

    /* FILTER_XTSTYLE_FACE_DATA: EFFECT_DATA_TYPE_PTR, 传零缓冲让 filter 认为有 face 数据 */
    static uint8_t face_buf[2048] = {0};
    v.dataType = EFFECT_DATA_TYPE_PTR;
    v.dataValue.ptrValue = face_buf;
    ImageEffect_ErrorCode rc_face = OH_EffectFilter_SetValue(f, "FILTER_XTSTYLE_FACE_DATA", &v);
    printf("  SetValue(FILTER_XTSTYLE_FACE_DATA): rc=%d\n", rc_face);

    /* 验证: GetValue 回读所有我们设的参数 */
    const char* keys[] = {
        "FILTER_XTSTYLE_TEMPLATE","FILTER_XTSTYLE_FORCE_ON","FILTER_XTSTYLE_PROCESS_MODE",
        "FILTER_XTSTYLE_TEMPERATURE","FILTER_XTSTYLE_SATURATION","FILTER_XTSTYLE_LIGHTSHADOW",
        "FILTER_XTSTYLE_FACE_DATA","FILTER_XTSTYLE_MODE", NULL
    };
    for (int i = 0; keys[i]; i++) {
        ImageEffect_Any out; memset(&out, 0, sizeof(out));
        ImageEffect_ErrorCode gr = OH_EffectFilter_GetValue(f, keys[i], &out);
        printf("  GetValue(%-30s) rc=%d type=%d int=%d float=%f ptr=%p\n",
            keys[i], gr, out.dataType, out.dataValue.int32Value,
            out.dataValue.floatValue, out.dataValue.ptrValue);
    }
    }   /* end of XtStyle block */

render:
    /* 4. 挂到 OH_ImageEffect chain 里跑 (AddXtStyleFilter 反汇编里就是这条路) */
    OH_ImageEffect* eff = OH_ImageEffect_Create("xmage_cli");
    if (!eff) { fprintf(stderr, "ImageEffect_Create returned NULL\n"); return 1; }

    ImageEffect_ErrorCode rc_add = OH_ImageEffect_AddFilterByFilter(eff, f);
    printf("[xmage_cli] AddFilterByFilter rc=%d\n", rc_add);

    rc_add = OH_ImageEffect_SetInputPixelmap(eff, input);
    printf("[xmage_cli] SetInputPixelmap rc=%d\n", rc_add);
    rc_add = OH_ImageEffect_SetOutputPixelmap(eff, output);
    printf("[xmage_cli] SetOutputPixelmap rc=%d\n", rc_add);

    ImageEffect_ErrorCode rc = OH_ImageEffect_Start(eff);
    printf("[xmage_cli] Start rc=%d\n", rc);

    OH_ImageEffect_Release(eff);
    /* 注意: filter 被 effect 持有, Release effect 会释放 filter, 不需要单独 Release */

    if (rc != EFFECT_SUCCESS) {
        OH_PixelmapNative_Release(input);
        OH_PixelmapNative_Release(output);
        return 1;
    }

    /* 5. 存 JPG */
    int sr = save_jpg(output, out_path, quality);
    OH_PixelmapNative_Release(input);
    OH_PixelmapNative_Release(output);

    if (sr == 0) { printf("[xmage_cli] saved %s\n", out_path); return 0; }
    return 1;
}
