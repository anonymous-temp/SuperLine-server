import android.system.Os;

/** Started as root by a cloud phone's remote-command channel: become uid/gid N (shell = 2000) with shell's groups, then run one sh -c command. */
public class Drop {
    public static void main(String[] a) throws Exception {
        int id = Integer.parseInt(a[0]);
        int[] groups = {id, 1004, 1007, 1011, 1015, 1028, 1078, 1079, 3001, 3002, 3003, 3006, 3009, 3011};
        try {
            Object os = Class.forName("libcore.io.Libcore").getField("os").get(null);
            os.getClass().getMethod("setgroups", int[].class).invoke(os, (Object) groups);
        } catch (Throwable t) {
            System.err.println("setgroups skipped: " + t);
        }
        Os.setgid(id);
        Os.setuid(id);
        ProcessBuilder pb = new ProcessBuilder("/system/bin/sh", "-c", a[1]);
        pb.inheritIO();
        System.exit(pb.start().waitFor());
    }
}
