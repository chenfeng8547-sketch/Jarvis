package org.jarvisassistant.app;

import android.os.Bundle;
import android.webkit.WebView;

import com.getcapacitor.BridgeActivity;

import java.io.File;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(JarvisNativePlugin.class);
        super.onCreate(savedInstanceState);
        // 外部私有目录放 debug_web 空文件才开 WebView 调试，方便 adb 联调，平时关闭
        File marker = new File(getExternalFilesDir(null), "debug_web");
        if (marker.exists()) WebView.setWebContentsDebuggingEnabled(true);
    }
}
